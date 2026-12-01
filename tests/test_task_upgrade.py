# Real-process upgrade, crash backoff and singleton regressions with a real task store.
# Fixture runtimes and agents remain confined to temporary homes, using synthetic box-a.
import json
import signal
import sys
from pathlib import Path
from unittest.mock import Mock, patch

from rbox.tasks import client, receive, worker
from rbox.launcher import supervisor
from rbox.tasks.files import durable_write
from test_task_upgrade_support import A, B, C, HASH, UpgradeFixture


class UpgradeTests(UpgradeFixture):
    def test_handoff_waits_for_all_inflight_states_and_next_claim_uses_b(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        supervisor = self.spawn(runtime_a)
        claims = self.wait_claims(1)
        self.assertEqual(claims[0]["runtime"], str(runtime_a))
        coordinator = claims[0]["pid"]
        runtime_b = self.runtime(B)
        self.accept(B)
        self.runtime(C)  # An extracted object without an acceptance record must not win.
        self.accept(A)  # Duplicate delivery must not move A to the end of accept order.
        self.release(B, "start", "run", "finish")
        for state, gates in (("PREPARING", ()), ("STARTING", ("start",)),
                             ("RUNNING", ("run",))):
            self.release(A, *gates)
            self.state(A, state)
            # The competing process exits on the singleton lock, giving a process barrier.
            contender = self.spawn(runtime_b, "coordinate")
            self.assertEqual(contender.wait(timeout=30), 0)
            self.assertEqual(self.json_file("coordinator.json")["pid"], coordinator)
            self.assertEqual(len(self.claims()), 1)
            self.assertEqual(self.database.get(B).state, "QUEUED")
        self.finish(A)
        self.state(B, "SUCCEEDED")
        claims = self.wait_claims(2)
        self.assertEqual([claim["task"] for claim in claims], [A, B])
        self.assertEqual(claims[1]["runtime"], str(runtime_b))
        self.assertNotEqual(claims[1]["pid"], coordinator)
        self.assertEqual([self.database.get(key).attempts for key in (A, B)], [1, 1])
        self.assertIsNone(supervisor.poll())
        self.assertTrue(runtime_a.is_dir())

    def test_crashing_b_backs_off_and_newer_c_recovers_without_claiming_b_twice(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        self.release(A, "start", "run", "finish")
        self.spawn(runtime_a)
        self.state(A, "SUCCEEDED")
        runtime_b = self.runtime(B, "    raise RuntimeError('fixture coordinator crash')\n")
        self.accept(B)
        self.wait_for(lambda: len(self.exit_history()) >= 3, "three recorded restart delays")
        self.assertEqual([record["delay"] for record in self.exit_history()[:3]], [1, 2, 4])
        self.assertEqual(self.database.get(B).state, "QUEUED")
        self.assertEqual(self.database.get(B).attempts, 0)
        with patch.object(receive, "kick"), \
                patch.object(receive, "imports", side_effect=AssertionError("candidate imported")):
            receipt = receive.inspect(self.root, B, HASH, 0)
        self.assertEqual(receipt["coordinator_exit"]["code"], 1)
        self.assertIsNone(receipt["coordinator_exit"]["signal"])
        self.assertIsInstance(receipt["coordinator_exit"]["time"], float)
        runtime_c = self.runtime(C)
        self.accept(C)
        self.release(B, "start", "run", "finish")
        self.release(C, "start", "run", "finish")
        self.state(B, "SUCCEEDED")
        self.state(C, "SUCCEEDED")
        claims = self.wait_claims(3)
        self.assertEqual([claim["task"] for claim in claims], [A, B, C])
        self.assertEqual([claim["runtime"] for claim in claims],
                         [str(runtime_a), str(runtime_c), str(runtime_c)])
        self.assertEqual([self.database.get(key).attempts for key in (A, B, C)], [1, 1, 1])
        self.assertTrue(runtime_b.is_dir())

    def test_supervisor_restart_from_a_selects_newest_even_if_terminal(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        self.release(A, "start", "run", "finish")
        supervisor = self.spawn(runtime_a)
        self.state(A, "SUCCEEDED")
        supervisor.terminate()
        self.assertEqual(supervisor.wait(timeout=30), 0)
        runtime_b = self.runtime(B)
        self.accept(B)
        self.release(B, "start", "run", "finish")
        runtime_c = self.runtime(C)
        self.accept(C)
        self.database.update(C, state="NOT_STARTED")
        self.spawn(runtime_a)
        self.state(B, "SUCCEEDED")
        self.assertEqual(self.wait_claims(2)[1]["runtime"], str(runtime_c))
        self.assertEqual(self.database.get(B).attempts, 1)
        self.assertEqual(self.database.get(C).attempts, 0)
        self.assertTrue(runtime_b.is_dir())

    def test_kick_selects_newest_without_import_and_preserves_callback_runtime(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        runtime_b = self.runtime(B)
        self.accept(B)
        durable_write(runtime_b / "rbox/__init__.py", b"raise RuntimeError('must not import')\n")
        durable_write(runtime_a.parent / "callback.json", b"{}")
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(receive, "imports", side_effect=AssertionError("candidate imported")), \
                patch.object(receive.subprocess, "Popen") as spawn:
            receive.kick(self.root, runtime_a)
        self.assertEqual([call.kwargs["env"]["PYTHONPATH"] for call in spawn.call_args_list],
                         [str(runtime_b), str(runtime_a)])
        runtime_b.rename(runtime_b.with_name("absent"))
        self.assertEqual(receive.newest_runtime(self.root), runtime_a)

    def test_import_time_failure_remains_observable_and_newer_c_recovers(self) -> None:
        runtime_a = self.runtime(A)
        self.accept(A)
        runtime_b = self.runtime(B)
        self.accept(B)
        durable_write(runtime_b / "rbox/__init__.py", b"raise RuntimeError('fixture import crash')\n")
        self.spawn(runtime_a)
        self.wait_for(lambda: self.json_file("coordinator-exit.json"), "import failure")
        environment = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        result = worker.runner.run([sys.executable, "-I", str(Path(receive.__file__)),
                                    "inspect", B, HASH, "0", "", "LOCAL_PENDING", "kick"], env=environment)
        self.assertEqual(result.code, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout)["coordinator_exit"]["code"], 1)
        runtime_c = self.runtime(C)
        self.accept(C)
        self.wait_for(lambda: self.json_file("coordinator.json").get("runtime") == str(runtime_c),
                      "C coordinator after import failure")
        # Agents remain frozen: B's broken agent import is a definitive startup failure.
        self.finish(A)
        self.wait_for(lambda: self.database.get(B).state == "NOT_STARTED", "B agent cannot import")
        self.finish(C)


class BackoffTests(UpgradeFixture):
    def test_delay_cap_clean_and_long_running_reset_and_missing_diagnostic(self) -> None:
        runtime = self.runtime(A)
        self.accept(A)
        codes = iter([1] * 10 + [0, -signal.SIGTERM, 1, 1])
        delays = []
        writes = []
        stop = Mock()
        stop.is_set.side_effect = lambda: len(delays) == 14
        stop.wait.side_effect = lambda delay: delays.append(delay)
        clock = iter([0] * 21 + [0, 0, 0, 600, 600, 600])

        with patch.object(supervisor, "stopped", stop.is_set), \
                patch.object(supervisor, "pause", stop.wait), \
                patch.object(supervisor, "run_coordinator", side_effect=lambda *_: next(codes)), \
                patch.object(supervisor.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(supervisor.os, "replace", side_effect=OSError("fixture lost diagnostic")), \
                patch.object(supervisor.json, "dump", side_effect=lambda data, _: writes.append(data)):
            supervisor.supervise(self.root)
        self.assertEqual(delays, [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 1, 1, 1, 2])
        self.assertEqual(writes[10]["signal"], signal.SIGTERM)
        self.assertIsNone(writes[10]["code"])
        self.assertEqual(receive.newest_runtime(self.root), runtime)

    def test_client_observation_keeps_the_coordinator_exit_diagnostic(self) -> None:
        runtime = self.runtime(A)
        self.accept(A)
        self.database.update(A, binding='["box-a","fixture"]')
        exit_record = {"code": 1, "signal": None, "time": 1.0, "delay": 2}
        raw = self.database.get(A).receipt()
        raw["coordinator_exit"] = exit_record
        with patch.object(client, "journal", return_value=self.database), \
                patch.object(client, "task_directory", return_value=runtime.parent), \
                patch.object(client, "remote_for"), patch.object(client, "query", return_value=raw):
            receipt, code = client.observe(A, False, 30)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["coordinator_exit"], exit_record)
        self.assertEqual(receipt["state"], "QUEUED")
        self.assertTrue(runtime.is_dir())
