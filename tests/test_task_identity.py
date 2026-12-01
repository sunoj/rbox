# Hermetic durable-task observation across ensured tailnet identity replacement.
# Exercises CLI, transport runner and journal without contacting or replaying a real box.
import base64
import io
import json
import shlex
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from rbox import cli, ensure, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32


class TaskIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(package, b"frozen fixture")
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        snapshot.journal().accept(spec, digest(package), "LOCAL_PENDING")
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        self.record = snapshot.journal().observed(KEY, "RUNNING", None, "original detail")
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured(ensure.stamp(self.box))
        self.status = json.loads(test_core.FIXTURE.read_bytes())
        peer = self.status["Peer"]["box-a"]
        peer.update(ID="replacement", PublicKey="nodekey:synthetic-replacement")
        self.raw: dict[str, object] = {"id": KEY, "state": "MISSING"}
        self.operations: list[str] = []
        run = patch.object(runner, "run", side_effect=self.fake_run)
        run.start()
        self.addCleanup(run.stop)

    def fake_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        if argv[:3] == ["tailscale", "status", "--json"]:
            return runner.Result(0, json.dumps(self.status).encode())
        if argv == ["tailscale", "ssh", "--help"]:
            return runner.Result(0)
        command = argv[-1]
        if command.startswith("python3 -c "):
            arguments = shlex.split(command)
            operation = arguments[3]
            self.assertEqual(arguments[-1], "no-kick")
            self.assertEqual(arguments[-2], snapshot.journal().get(KEY).state)
            self.operations.append(operation)
            return runner.Result(0, json.dumps(self.raw).encode())
        if command == "bash -s 2>&1":
            return runner.Result(0, b"ensure complete\n")
        if "stamp" in command:
            return runner.Result(0)
        raise AssertionError(f"Unexpected remote command: {command}")

    def ensured(self) -> None:
        with patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ensure.ensure(Remote(self.box)), 0)

    def response(self, state: str, code: int | None = None) -> None:
        self.raw = self.record.receipt()
        self.raw.update(state=state, command_exit=code, detail="original detail",
                        log=base64.b64encode(b"original log\n").decode(), offset=0, next_offset=13)

    def task(self, wait: bool) -> tuple[dict[str, object], int]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["task", KEY] + (["--wait", "--timeout", "1"] if wait else []))
        return json.loads(output.getvalue()), code

    def test_before_ensure_task_and_wait_give_precise_instruction(self) -> None:
        for wait in (False, True):
            with self.subTest(wait=wait), redirect_stderr(io.StringIO()) as error:
                code = cli.main(["task", KEY] + (["--wait"] if wait else []))
            self.assertEqual(code, 1)
            self.assertIn("box identity changed since acceptance; run rbox ensure box-a, "
                          "then query again", error.getvalue())
        self.assertEqual(self.operations, [])
        self.assertEqual(snapshot.journal().get(KEY).state, "RUNNING")

    def test_after_ensure_missing_is_unknown_with_original_binding(self) -> None:
        self.ensured()
        for wait in (False, True):
            receipt, code = self.task(wait)
            self.assertEqual(code, 76 if wait else 0)
            self.assertEqual(receipt["state"], "UNKNOWN")
            self.assertIn("box identity changed after acceptance (was synthetic-box-a, "
                          "now replacement)", receipt["detail"])
            self.assertIn("original task is missing; command was not rerun", receipt["detail"])
            self.assertIn("fresh submit", receipt["detail"])
        stored = snapshot.journal().get(KEY)
        self.assertEqual(stored.binding, self.record.binding)
        self.assertEqual(stored.attempts, 0)
        self.assertEqual(self.operations, ["inspect", "inspect"])

    def test_after_ensure_found_outcome_and_original_exit_are_reported(self) -> None:
        self.ensured()
        self.response("FAILED", 75)
        receipt, code = self.task(True)
        self.assertEqual((receipt["state"], receipt["command_exit"], code), ("FAILED", 75, 75))
        self.assertIn("box identity changed after acceptance", receipt["detail"])
        self.assertIn("original detail", receipt["detail"])
        self.assertEqual(self.operations, ["inspect"])

    def test_after_ensure_running_task_is_observed_without_delivery(self) -> None:
        self.ensured()
        self.response("RUNNING")
        receipt, code = self.task(False)
        self.assertEqual((receipt["state"], code), ("RUNNING", 0))
        self.assertIn("identity changed", receipt["detail"])
        self.assertEqual(self.operations, ["inspect"])

    def test_after_ensure_queued_snapshot_is_unknown_without_regressing_journal(self) -> None:
        self.ensured()
        self.response("QUEUED")
        receipt, code = self.task(True)
        self.assertEqual((receipt["state"], code), ("UNKNOWN", 76))
        self.assertIn("box state rolled back after observation (journal RUNNING, box QUEUED)",
                      receipt["detail"])
        self.assertIn("command was not rerun", receipt["detail"])
        self.assertEqual(snapshot.journal().get(KEY).state, "UNKNOWN")
        self.assertEqual(self.operations, ["inspect"])

    def test_contacting_replacement_without_ensure_still_requires_ensure(self) -> None:
        self.ensured()
        state = State(self.box.name)
        for reset in (False, True):
            state.data.pop("ensure_stamp", None)
            state.data["reset_pending"] = reset
            state.save()
            with self.subTest(reset=reset), self.assertRaisesRegex(RuntimeError, "run rbox ensure box-a"):
                client.observe(KEY, True, 1)
        self.assertEqual(self.operations, [])

    def test_uncertain_acceptance_missing_on_replacement_is_unknown(self) -> None:
        snapshot.journal().update(KEY, state="LOCAL_PENDING")
        self.ensured()
        receipt, code = self.task(True)
        self.assertEqual((receipt["state"], code), ("UNKNOWN", 76))
        self.assertIn("command was not rerun", receipt["detail"])

    def test_after_ensure_wrong_payload_head_or_spec_is_rejected(self) -> None:
        self.ensured()
        for field, value in (("payload_hash", "d" * 64), ("head", "d" * 40),
                             ("spec_digest", "d" * 64), ("spec_digest", None)):
            self.response("FAILED", 7)
            if value is None:
                self.raw.pop(field)
            else:
                self.raw[field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "identity"):
                client.observe(KEY, True, 1)
        self.assertEqual(snapshot.journal().get(KEY).state, "RUNNING")

    def test_task_log_observes_replacement_and_keeps_collected_bytes(self) -> None:
        self.ensured()
        self.response("RUNNING")
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(client.collect(KEY), b"original log\n")
        self.assertIn("identity changed after acceptance", error.getvalue())
        self.raw = {"id": KEY, "state": "MISSING"}
        with self.assertRaisesRegex(ValueError, "remote task is missing"):
            client.collect(KEY)
        self.assertEqual((snapshot.task_directory(KEY) / "collected.log").read_bytes(), b"original log\n")
        self.assertIn("original task is missing; command was not rerun", snapshot.journal().get(KEY).detail)
        self.assertIn("fresh submit", snapshot.journal().get(KEY).detail)
        self.assertEqual(snapshot.journal().get(KEY).state, "UNKNOWN")
        self.assertEqual(self.operations, ["inspect", "inspect"])

    def test_task_log_before_ensure_requires_explicit_ensure(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "run rbox ensure box-a, then query again"):
            client.collect(KEY)
        self.assertEqual(self.operations, [])

    def test_resume_after_ensure_never_uploads_to_replacement(self) -> None:
        self.ensured()
        for state in ("RUNNING", "LOCAL_PENDING"):
            snapshot.journal().update(KEY, state=state)
            with self.subTest(state=state), self.assertRaisesRegex(RuntimeError, "identity changed"):
                client.resume(KEY)
        self.assertEqual(self.operations, [])

    def test_mid_observation_identity_flip_still_aborts(self) -> None:
        self.ensured()
        self.response("RUNNING")
        def query_then_change(*args: object, **kwargs: object) -> dict[str, object]:
            raw = original(*args, **kwargs)
            self.status["Peer"]["box-a"].update(ID="third-node", PublicKey="nodekey:synthetic-third")
            return raw
        original = client.query
        with patch.object(client, "query", side_effect=query_then_change), patch.object(client, "Event"):
            with self.assertRaisesRegex(RuntimeError, "Box identity changed during operation"):
                client.observe(KEY, True, 2)
        self.assertEqual(self.operations, ["inspect"])


if __name__ == "__main__":
    unittest.main()
