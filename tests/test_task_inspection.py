# Concurrent inspection and delayed receipt regressions through the real client and journal.
# Uses stdlib file locks, threads and a receiver-backed fake transport; no remote execution.
import fcntl
import json
import shlex
import tempfile
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rbox import config, runner
from rbox.remote import Remote
from rbox.tasks import client, receive
from rbox.tasks.files import digest
from rbox.tasks.model import Record, Spec
from rbox.tasks.store import Store

KEY = "a" * 32


class InspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "task"
        self.directory.mkdir()
        self.package = self.directory / "payload.tar.gz"
        self.package.write_bytes(b"frozen fixture")
        self.local = Store(self.root / "local/tasks.sqlite")
        self.inbox = self.root / "remote/inbox"
        self.database = Store(self.inbox / "tasks.sqlite")
        (self.inbox / "objects" / KEY / "runtime").mkdir(parents=True)
        self.spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.record = self.local.accept(self.spec, digest(self.package), "LOCAL_PENDING")
        self.local.bind(KEY, json.dumps(["node-a", "key-a"]), "boot-a")
        self.database.accept(self.spec, self.record.digest, "LOCAL_PENDING")
        self.database.update(KEY, state="QUEUED")
        self.remote = Mock(spec=Remote)
        self.remote.box = config.Box(config.BoxName("box-a"))
        self.remote.peer = SimpleNamespace(identity=("node-a", "key-a"))
        self.remote.expected_identity = self.remote.peer.identity
        self.remote.execute.side_effect = self.execute
        self.requests: list[list[str]] = []
        for name, value in (("journal", self.local), ("task_directory", self.directory),
                            ("remote_for", self.remote)):
            mocked = patch.object(client, name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        kick = patch.object(receive, "kick")
        self.kick = kick.start()
        self.addCleanup(kick.stop)

    def execute(self, command: str, **kwargs: object) -> runner.Result:
        if command == "cat /proc/sys/kernel/random/boot_id":
            return runner.Result(0, b"boot-a\n")
        operation, key, expected, *arguments = shlex.split(command)[3:]
        if operation == "inspect":
            self.requests.append(arguments)
            offset, seq, basis, policy = arguments
            raw = receive.inspect(self.inbox, key, expected, int(offset), int(seq) if seq else None,
                                  self.root / "launch", observed=basis, no_kick=policy == "no-kick")
        else:
            self.assertEqual(operation, "accept")
            raw = {**self.record.receipt(), "state": "QUEUED"}
        return runner.Result(0, json.dumps(raw).encode())

    def test_all_inspection_paths_refresh_stale_captured_records_before_query(self) -> None:
        def advanced(*args: object, **kwargs: object) -> Remote:
            if operation == "collect":
                self.local.observed(KEY, "RUNNING", None, "newer observation")
            return self.remote

        bind = self.local.bind

        def bound(*args: object, **kwargs: object) -> Record:
            captured = bind(*args, **kwargs)
            self.local.observed(KEY, "RUNNING", None, "newer observation")
            return captured

        get = self.local.get

        def captured_get(key: str) -> Record:
            nonlocal reads
            captured = get(key)
            reads += 1
            if operation == "observe" and reads == 2:
                self.local.observed(KEY, "RUNNING", None, "newer observation")
            return captured

        for operation in ("observe", "collect", "deliver"):
            with self.subTest(operation=operation):
                self.local.update(KEY, state="QUEUED", detail="")
                self.requests.clear()
                self.kick.reset_mock()
                reads = 0
                with patch.object(client, "remote_for", side_effect=advanced), \
                        patch.object(self.local, "bind", side_effect=bound), \
                        patch.object(self.local, "get", side_effect=captured_get):
                    if operation == "observe":
                        receipt, code = client.observe(KEY, False, 5)
                        self.assertEqual((receipt["state"], code), ("UNKNOWN", 0))
                    elif operation == "collect":
                        self.assertEqual(client.collect(KEY), b"")
                    else:
                        self.assertEqual(client.resume(KEY)["state"], "UNKNOWN")
                self.assertEqual(self.requests[0][2:], ["RUNNING", "kick"])
                self.kick.assert_not_called()
                self.assertEqual(self.local.get(KEY).state, "UNKNOWN")
                self.assertIn("journal RUNNING, box QUEUED", self.local.get(KEY).detail)

    def test_helper_refreshes_record_advanced_by_another_observer(self) -> None:
        captured = self.local.observed(KEY, "QUEUED", None, "")
        self.local.observed(KEY, "RUNNING", None, "")
        raw, receipt = client.inspect_and_remember(self.remote, captured.spec.id)
        self.assertEqual(raw["state"], "QUEUED")
        self.assertEqual(self.requests[0][2], "RUNNING")
        self.kick.assert_not_called()
        self.assertEqual(receipt["state"], "UNKNOWN")

    def test_delayed_starting_response_leaves_entire_newer_record_unchanged(self) -> None:
        basis = self.local.observed(KEY, "STARTING", None, "starting")
        self.local.observed(KEY, "RUNNING", None, "running")
        current = self.local.observation_failed(KEY, client.observation_error(TimeoutError()))
        receipt = client.remember(basis, basis.receipt())
        self.assertEqual(receipt["state"], "RUNNING")
        self.assertEqual(self.local.get(KEY), current)

    def test_response_behind_basis_is_rollback_even_after_journal_advances(self) -> None:
        basis = self.local.observed(KEY, "STARTING", None, "")
        self.local.observed(KEY, "RUNNING", None, "")
        receipt = client.remember(basis, {**basis.receipt(), "state": "QUEUED"})
        self.assertEqual(receipt["state"], "UNKNOWN")
        self.assertIn("journal STARTING, box QUEUED", receipt["detail"])

    def test_late_acceptance_receipt_preserves_concurrent_running_observation(self) -> None:
        for shortcut in (False, True):
            with self.subTest(shortcut=shortcut):
                with self.local.transaction() as connection:
                    connection.execute("UPDATE tasks SET state='LOCAL_PENDING', receipt_received=0, "
                                       "receipt_seq=NULL WHERE id=?", (KEY,))
                with self.database.transaction() as connection:
                    connection.execute("DELETE FROM tasks WHERE id=?", (KEY,))
                with patch.object(client, "require_frozen"), \
                        patch("rbox.delivery.upload.upload", side_effect=lambda *args:
                              self.accept_during_upload(shortcut)):
                    receipt = client.resume(KEY)
                self.assertEqual(receipt["state"], "RUNNING")
                expected = self.running if shortcut else replace(self.running, accept_sent=True)
                self.assertEqual(self.local.get(KEY), expected)

    def accept_during_upload(self, shortcut: bool) -> dict[str, object] | None:
        with (self.directory / "observe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.database.accept(self.spec, self.record.digest, "LOCAL_PENDING")
        self.database.update(KEY, state="RUNNING")
        client.observe(KEY, False, 5)
        self.running = self.local.get(KEY)
        return {**self.record.receipt(), "state": "QUEUED"} if shortcut else None

    def test_same_task_queries_serialize_until_first_remember_commits(self) -> None:
        first_query, second_attempt, release = Event(), Event(), Event()
        events: list[str] = []
        real_flock, real_remember = fcntl.flock, client.remember

        def flock(fd: object, operation: int) -> None:
            if first_query.is_set():
                second_attempt.set()
            real_flock(fd, operation)

        def query(remote: Remote, record: Record, *args: object, **kwargs: object) -> dict[str, object]:
            events.append("query " + record.state)
            if not first_query.is_set():
                first_query.set()
                self.assertTrue(release.wait(5))
            return {**record.receipt(), "state": "RUNNING"}

        def remember(record: Record, raw: dict[str, object]) -> dict[str, object]:
            receipt = real_remember(record, raw)
            events.append("committed " + str(receipt["state"]))
            return receipt

        with patch.object(fcntl, "flock", side_effect=flock), \
                patch.object(client, "query", side_effect=query), \
                patch.object(client, "remember", side_effect=remember), ThreadPoolExecutor(2) as pool:
            first = pool.submit(client.inspect_and_remember, self.remote, KEY)
            try:
                self.assertTrue(first_query.wait(5))
                second = pool.submit(client.inspect_and_remember, self.remote, KEY)
                self.assertTrue(second_attempt.wait(5))
                self.assertEqual(events, ["query LOCAL_PENDING"])
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)[1]["state"], "RUNNING")
            self.assertEqual(second.result(timeout=5)[1]["state"], "RUNNING")
        self.assertEqual(events, ["query LOCAL_PENDING", "committed RUNNING",
                                  "query RUNNING", "committed RUNNING"])

    def test_acceptance_reconciliation_holds_the_observation_lock(self) -> None:
        held: list[bool] = []
        real = client.remember

        def remember(record: Record, raw: dict[str, object]) -> dict[str, object]:
            with (self.directory / "observe.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return real(record, raw)

        with self.database.transaction() as connection:
            connection.execute("DELETE FROM tasks WHERE id=?", (KEY,))
        with patch.object(client, "require_frozen"), patch.object(client, "remember", remember), \
                patch("rbox.delivery.upload.upload", return_value=None):
            client.resume(KEY)
        self.assertEqual(held[-1], True)

    def test_obsolete_acceptance_receipt_still_records_markers(self) -> None:
        self.local.observed(KEY, "RUNNING", None, "")
        markers = {"seq": 7, "instance": "a" * 32, "launch": "launch-a"}
        stored = self.local.observed(KEY, "QUEUED", None, "", markers, basis="LOCAL_PENDING")
        self.assertEqual((stored.state, stored.seq, stored.instance, stored.launch),
                         ("RUNNING", 7, "a" * 32, "launch-a"))

    def test_failed_inspection_uses_request_basis_and_locks_error_writes(self) -> None:
        def failure(*args: object, **kwargs: object) -> dict[str, object]:
            self.local.observed(KEY, "RUNNING", None, "newer observation")
            raise TimeoutError()
        with patch.object(client, "query", side_effect=failure):
            receipt, code = client.observe(KEY, False, 10)
        self.assertEqual(code, 75)
        self.assertEqual(receipt["state"], "RUNNING")
        self.assertIsNone(receipt["observation_error"])
        held = []
        original = self.local.observation_failed
        def failed(*args: object, **kwargs: object) -> Record:
            with (self.directory / "observe.lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(True)
            return original(*args, **kwargs)
        self.remote.execute.side_effect = TimeoutError()
        with patch.object(self.local, "observation_failed", side_effect=failed):
            client.observe(KEY, False, 10)
        self.assertEqual(held, [True])

    def test_result_pushed_during_a_failed_query_returns_the_local_terminal_receipt(self) -> None:
        for wait in (False, True):
            self.local.observed(KEY, "RUNNING", None, "running")
            def pushed(*args: object, **kwargs: object) -> dict[str, object]:
                self.local.observed(KEY, "FAILED", 3, "pushed result")
                raise TimeoutError()
            with patch.object(client, "query", side_effect=pushed):
                receipt, code = client.observe(KEY, wait, 10)
            self.assertEqual((receipt["state"], receipt["observation"]), ("FAILED", "local"))
            self.assertEqual(code, 3 if wait else 0)
            self.local.update(KEY, state="RUNNING", command_exit=None)

    def test_provider_cooldown_falls_back_to_last_observation_as_unreachable(self) -> None:
        from rbox.instabox.conflict import ProviderBusy
        self.local.observed(KEY, "RUNNING", None, "running before the lockout")
        self.remote.execute.side_effect = ProviderBusy(
            "POST", "cooldown", "cooling down until 2026-11-11T14:05:00Z")
        for wait, expected in ((False, 75), (True, 75)):
            with patch.object(client.Event, "wait"):
                receipt, code = client.observe(KEY, wait, 0.05 if wait else 10)
            self.assertEqual(code, expected)
            self.assertEqual((receipt["state"], receipt["observation"]), ("RUNNING", "unreachable"))
            self.assertEqual(receipt["observation_error"]["classification"], "cooldown")
            self.assertIn("cooling down until 2026-11-11T14:05:00Z", receipt["observation_error"]["message"])
        self.assertEqual(self.local.get(KEY).state, "RUNNING")
