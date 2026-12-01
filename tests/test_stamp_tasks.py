# Frozen component identity and durable acceptance regressions without a remote box.
# Uses synthetic Git responses, stdin archives and mocked publication; never launches a worker.
import builtins
import hashlib
import io
import json
import shlex
import sys
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_core
from rbox import ensure, runner, stamps
from rbox.tasks import agent, client, receive, snapshot
from rbox.tasks.files import digest
from rbox.tasks.model import Record, Spec


class StampTaskTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        # No free-space floor: the default 10 GiB would make acceptance depend on the host disk.
        self.box = replace(self.box, min_free_gib=0)

    def freeze(self) -> tuple[str, bytes]:
        results = [runner.Result(0, str(self.root).encode()), runner.Result(0),
                   runner.Result(0, b"b" * 40)]
        with patch.object(runner, "run", side_effect=results), \
                patch.object(snapshot.scheduling, "repo_key", return_value="demo"), \
                patch.object(snapshot, "freeze_inputs"), \
                patch.object(snapshot.protocol, "freeze", return_value=None):
            key = snapshot.create(self.box, str(self.root), ["true"], env=[],
                                  jobs_count=None, untracked=False)
        return key, (snapshot.task_directory(key) / "payload.tar").read_bytes()

    def test_submit_freezes_components_with_the_original_stamp(self) -> None:
        key, payload = self.freeze()
        record = snapshot.journal().get(key)
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as archive:
            stream = archive.extractfile("runtime/stamp-components.json")
            assert stream is not None
            with stream:
                components = json.load(stream)
        self.assertEqual(components, ensure.components(self.box))
        self.assertEqual(stamps.digest(components), record.spec.stamp)
        self.assertEqual(record.spec.head, "b" * 40)

    def test_durable_acceptance_names_packages_or_falls_back_to_prefixes(self) -> None:
        key, payload = self.freeze()
        root = self.root / ".rbox"
        root.mkdir()
        installed = ensure.components(replace(self.box, packages=("lld",)))
        (root / "stamp").write_text(stamps.digest(installed))
        components = root / "stamp-components.json"
        components.write_text(json.dumps(installed))
        for present in (True, False):
            if not present:
                components.unlink()
            with patch.object(receive.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload))), \
                    patch.object(receive, "imports"), \
                    patch("rbox.tasks.files.boot_id", return_value="boot-a"), \
                    patch.object(receive, "publish") as publish, patch.object(receive, "kick") as kick:
                with self.assertRaises(ValueError) as error:
                    self.stage(root / "inbox", key, payload)
                    receive.accept(root / "inbox", key, digest(
                        snapshot.task_directory(key) / "payload.tar"), len(payload), "boot-a")
            message = str(error.exception)
            self.assertIn(ensure.stamp(self.box)[:12], message)
            self.assertIn(stamps.digest(installed)[:12], message)
            self.assertEqual("differs: packages" in message, present)
            publish.assert_not_called()
            kick.assert_not_called()

    def test_matching_durable_stamp_is_accepted(self) -> None:
        key, payload = self.freeze()
        root = self.root / ".rbox"
        root.mkdir()
        (root / "stamp").write_text(ensure.stamp(self.box))
        with patch.object(receive.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload))), \
                patch.object(receive, "imports"), patch("rbox.tasks.files.boot_id", return_value="boot-a"), \
                patch.object(receive, "publish", return_value={"state": "QUEUED"}) as publish, \
                patch.object(receive, "kick") as kick:
            self.stage(root / "inbox", key, payload)
            receipt = receive.accept(root / "inbox", key, digest(
                snapshot.task_directory(key) / "payload.tar"), len(payload), "boot-a")
        self.assertEqual(receipt["state"], "QUEUED")
        publish.assert_called_once()
        kick.assert_called_once()

    def test_receiver_rejects_old_frozen_runtime_with_prefixes_and_remedy(self) -> None:
        key, payload = self.freeze()
        legacy = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as source, \
                tarfile.open(fileobj=legacy, mode="w:gz") as target:
            for member in source:
                if member.name.startswith("runtime/rbox/stamps/") or \
                        member.name == "runtime/stamp-components.json":
                    continue
                if member.name == "runtime/rbox/jobs.py":
                    # Older validators import no stamp package; only valid fixture inputs reach this seam.
                    data = (b"def validate_run(command, jobs, env, timeout):\n"
                            b"    assert command == ['true'] and jobs >= 1 and not env and timeout == 0\n")
                    member.size = len(data)
                    target.addfile(member, io.BytesIO(data))
                    continue
                target.addfile(member, source.extractfile(member))
        payload = legacy.getvalue()
        root = self.root / ".rbox"
        root.mkdir()
        (root / "stamp").write_text("a" * 64)
        endpoint = self.root / "receive.py"
        source = shlex.split(client.endpoint("accept", snapshot.journal().get(key)))[2]
        endpoint.write_text(source.replace(
            "from rbox.tasks.files import boot_id", 'boot_id = lambda: "boot-a"'))
        self.stage(root / "inbox", key, payload)
        result = runner.run([sys.executable, "-I", str(endpoint), "accept", key,
                             hashlib.sha256(payload).hexdigest(), str(len(payload)), "boot-a"],
                            data=payload)
        self.assertEqual(result.code, 1)
        self.assertIn(ensure.stamp(self.box)[:12].encode(), result.stderr)
        self.assertIn(b"actual aaaaaaaaaaaa", result.stderr)
        self.assertIn(b"rbox ensure box-a", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(b"ImportError", result.stderr)
        self.assertFalse((root / "inbox/tasks.sqlite").exists())
        self.assertEqual(list((root / "inbox/objects").iterdir()), [])

    def stage(self, root: Path, key: str, payload: bytes) -> None:
        with receive.partial(root, key, hashlib.sha256(payload).hexdigest(), len(payload)) as package:
            package.write_bytes(payload)

    def test_agent_import_failure_uses_prefixes_and_remedy_under_the_lock(self) -> None:
        spec = Spec("a" * 32, "box-a", "builder", "demo", "b" * 40,
                    ("true",), (), 1, ensure.stamp(self.box), 0, 1)
        record = Record(spec, "c" * 64, "PREPARING")
        root = self.root / ".rbox"
        root.mkdir()
        original = builtins.__import__

        def legacy_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "rbox.stamps.diagnostic":
                raise ImportError("fixture runtime lacks stamp diagnostics")
            return original(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=legacy_import), \
                patch.object(agent, "callback", side_effect=lambda action, rec: "fixture-" + action):
            source = agent.script(record)
        start = source.index("fixture-guard || exit 75\n") + len("fixture-guard || exit 75\n")
        end = source.index(" > \"$job/directory\"", start)
        guard = source[start:source.rfind("\n", start, end)]
        for actual in ("a" * 64, "", spec.stamp):
            (root / "stamp").write_text(actual)
            result = runner.run(["/bin/bash", "-s"], data=guard.encode())
            self.assertEqual(result.code, int(actual != spec.stamp), result.stderr)
            if actual != spec.stamp:
                self.assertIn(spec.stamp[:12].encode(), result.stderr)
                self.assertIn((actual[:12] or "missing").encode(), result.stderr)
                self.assertIn(b"rbox ensure box-a", result.stderr)
        self.assertNotIn("RBOX_STAMP_CHECK", guard)
        self.assertLess(source.index("exec 9>"), start)

    def test_receiver_import_failure_accepts_matching_stamp_and_refuses_missing(self) -> None:
        root = self.root / ".rbox"
        root.mkdir()
        expected = ensure.stamp(self.box)
        with patch.dict(sys.modules, {"rbox.stamps.diagnostic": None}):
            with self.assertRaisesRegex(ValueError, "actual missing; run `rbox ensure box-a`"):
                receive.check_stamp(expected, {}, self.root, "box-a")
            (root / "stamp").write_text(expected)
            receive.check_stamp(expected, {}, self.root, "box-a")
