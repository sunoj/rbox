# Regression coverage for standalone acceptance of older frozen runtimes and staging races.
# Uses real receiver subprocesses and isolated files; worker execution is disabled at the endpoint seam.
import fcntl
import hashlib
import io
import json
import shlex
import shutil
import sys
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from clean_support import CleanFixture
import test_task_work_clean
from unittest.mock import patch

import test_stamp_tasks
from rbox import ensure, runner
from rbox.tasks import client, receive, snapshot


class AdmissionRegressionTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp
    freeze = test_stamp_tasks.StampTaskTests.freeze
    stage = test_stamp_tasks.StampTaskTests.stage

    def request(self, operation: str, *, legacy: bool = False, removed: bool = False,
                pressure: bool = False) -> runner.Result:
        if pressure:
            # A floor above the 64 MiB pressure probe and below its unpressured 2 ** 50.
            self.box = replace(self.box, min_free_gib=1)
        key, payload = self.freeze()
        if legacy:
            output = io.BytesIO()
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as source, \
                    tarfile.open(fileobj=output, mode="w:gz") as target:
                for member in source:
                    if not member.name.startswith("runtime/rbox/delivery/"):
                        target.addfile(member, source.extractfile(member))
            payload = output.getvalue()
        root = self.root / ".rbox"
        root.mkdir()
        (root / "stamp").write_text(ensure.stamp(self.box))
        self.stage(root / "inbox", key, payload)
        record = snapshot.journal().get(key)
        command = shlex.split(client.endpoint(operation, record, str(len(payload)), "boot-a"))
        source = command[2].replace("from rbox.tasks.files import boot_id", 'boot_id = lambda: "boot-a"')
        source = source.replace('\nif __name__ == "__main__":',
                                '\nkick = lambda *args: None\nif __name__ == "__main__":')
        if pressure:
            source = self.pressure_source(source, root)
        if removed:
            publication = "            result = publish(root, staging, spec, expected, generation)"
            source = source.replace(publication, publication + "\n            shutil.rmtree(uploaded.parent)")
        return runner.run([sys.executable, "-I", "-c", source, operation, key,
                           hashlib.sha256(payload).hexdigest(), str(len(payload)), "boot-a"])

    def pressure_source(self, source: str, root: Path) -> str:
        fixture = SimpleNamespace(root=root, old=0)
        fixture.age = lambda path: None
        fixture.directory = lambda name: CleanFixture.directory(fixture, name)
        work = test_task_work_clean.TaskWorkCleanTests.task(fixture, 1)
        probe = ("\nshutil.disk_usage = lambda root: types.SimpleNamespace(free="
                 f"(64 * 1024 ** 2 if Path({str(work)!r}).exists() else 2 ** 50))\n")
        # The receiver and isolated cleaner both see the same directory-dependent disk probe.
        child = "from pathlib import Path\n" + probe
        marker = '\nif __name__ == "__main__":'
        # Install the child probe before its cleanup loop.
        setup = ("\nimport types\n" + probe + "CAPACITY_SOURCE = CAPACITY_SOURCE.replace("
                 "'root = Path(sys.argv[1])', " + repr(child + 'root = Path(sys.argv[1])') + ")\n")
        return source.replace(marker, setup + marker)

    def test_receiver_reclaims_recent_terminal_work_before_publication(self) -> None:
        result = self.request("accept", pressure=True)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "QUEUED")
        self.assertFalse((self.root / '.rbox/task-work' / f'{1:032x}').exists())

    def test_capacity_refusal_keeps_json_signal_and_reports_exact_floor(self) -> None:
        with patch('rbox.delivery.capacity.capacity_source', return_value='pass'):
            result = self.request('accept', pressure=True)
        self.assertEqual(result.code, 1)
        refusal = json.loads(result.stdout)
        self.assertIs(refusal['accept_refused'], True)
        self.assertRegex(refusal['error'], r'Insufficient task result capacity: '
                         r'67108864 bytes free; requires [0-9]+ bytes')

    def test_old_payload_is_accepted_through_shipped_subprocess(self) -> None:
        result = self.request("accept", legacy=True)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "QUEUED")
        self.assertEqual(list((self.root / ".rbox").glob("sync.task-*")), [])

    def test_removed_partial_after_publish_still_returns_receipt(self) -> None:
        result = self.request("accept", removed=True)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "QUEUED")

    def test_accepted_offset_returns_receipt_without_recreating_partial(self) -> None:
        result = self.request("accept")
        self.assertEqual(result.code, 0, result.stderr)
        receipt = json.loads(result.stdout)
        root = self.root / ".rbox/inbox"
        with patch.object(receive, "kick"):
            observed = receive.upload_offset(root, receipt["id"], receipt["payload_hash"], 1)
        self.assertEqual(observed["state"], "QUEUED")
        self.assertEqual(list(root.parent.glob("sync.task-*")), [])
        with patch.object(receive, "kick"):
            chunk = receive.append_chunk(root, receipt["id"], receipt["payload_hash"], 1, 0, 1)
        self.assertEqual(chunk["state"], "QUEUED")
        self.assertEqual(list(root.parent.glob("sync.task-*")), [])

    def test_lock_waiter_returns_receipt_after_first_accept_removes_staging(self) -> None:
        result = self.request("accept")
        self.assertEqual(result.code, 0, result.stderr)
        receipt = json.loads(result.stdout)
        root = self.root / ".rbox/inbox"
        original = fcntl.flock

        def removed(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX:
                for staging in root.parent.glob("sync.task-*"):
                    shutil.rmtree(staging)
            original(descriptor, operation)

        with patch.object(receive, "inspect", side_effect=[{"state": "MISSING"}, receipt]), \
                patch.object(receive.fcntl, "flock", side_effect=removed):
            observed = receive.upload_offset(root, receipt["id"], receipt["payload_hash"], 1)
        self.assertEqual(observed, receipt)
        self.assertEqual(list(root.parent.glob("sync.task-*")), [])

    def test_partial_disappearing_while_lock_waits_is_a_clean_error(self) -> None:
        root = self.root / ".rbox/inbox"
        original = fcntl.flock

        def removed(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX:
                for staging in root.parent.glob("sync.task-*"):
                    shutil.rmtree(staging)
            original(descriptor, operation)

        with patch.object(receive.fcntl, "flock", side_effect=removed):
            with self.assertRaisesRegex(ValueError, "staging disappeared"):
                receive.upload_offset(root, "a" * 32, "b" * 64, 1)


if __name__ == "__main__":
    unittest.main()
