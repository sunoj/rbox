# Hermetic interruption and node-survivor regressions for the actual E2E fixture classes.
# Mocks transport, procfs and mounts; uses only synthetic private homes and stdlib unittest.
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import process_support as support
import test_task_upgrade_support as upgrade

sys.path.insert(0, str(Path(__file__).with_name("e2e")))
import remote_workflow as workflow
import remote_tasks as tasks
import remote_sync_retry as sync
import remote_target_cap as cap
import remote_results as results
import remote_exec as execute
import remote_hiboss_node as node


class InterruptCleanupTests(unittest.TestCase):
    def exercise(self, base: type[unittest.TestCase], phase: str,
                 failure: type[BaseException]) -> None:
        class Probe(base):
            __unittest_skip__ = False

            def setUp(self) -> None:
                super().setUp()
                if phase == "setup":
                    raise failure("fixture probe")

            def runTest(self) -> None:
                if phase == "body":
                    raise failure("fixture probe")

            def tearDown(self) -> None:
                if phase == "teardown":
                    raise failure("fixture probe")

        case = Probe()
        owner = upgrade if issubclass(base, upgrade.UpgradeFixture) else workflow
        with patch.object(workflow.workflow_transport, "install"), \
                patch.object(results.server, "Server"), \
                patch.object(results.RemoteResults, "start_receiver"), \
                patch.object(upgrade.UpgradeFixture, "stop_processes"), \
                patch.object(support, "stop_home"), \
                patch.object(owner, "cleanup_homes", wraps=support.cleanup_homes) as cleanup:
            try:
                outcome = unittest.TestResult()
                if failure is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        case.run(outcome)
                else:
                    case.run(outcome)
                    self.assertEqual(len(outcome.failures) + len(outcome.skipped), 1)
                cleanup.assert_called_once()
                root = case.home if owner is upgrade else case.root
                self.assertFalse(root.exists())
            finally:
                root = getattr(case, "home", None) if owner is upgrade else getattr(case, "root", None)
                if root is not None and root.exists():
                    support.cleanup_homes(root, (root,))

    def test_interrupt_drains_each_workflow_fixture_once(self) -> None:
        for base in (workflow.RemoteWorkflow, tasks.RemoteTasks, sync.RemoteSyncRetry,
                     cap.RemoteTargetCap, results.RemoteResults, execute.RemoteExec):
            for phase in ("setup", "body", "teardown"):
                with self.subTest(fixture=base.__name__, phase=phase):
                    self.exercise(base, phase, KeyboardInterrupt)

    def test_interrupt_drains_upgrade_fixture_once(self) -> None:
        for phase in ("setup", "body", "teardown"):
            with self.subTest(phase=phase):
                self.exercise(upgrade.UpgradeFixture, phase, KeyboardInterrupt)

    def test_failure_and_skip_keep_normal_single_cleanup(self) -> None:
        for failure in (AssertionError, unittest.SkipTest):
            with self.subTest(failure=failure.__name__):
                self.exercise(workflow.RemoteWorkflow, "body", failure)

    def test_interrupt_cleanup_failure_is_loud_and_preserves_home(self) -> None:
        class Probe(workflow.RemoteWorkflow):
            __unittest_skip__ = False

            def runTest(self) -> None:
                raise KeyboardInterrupt("fixture probe")

        case = Probe()
        with patch.object(workflow.workflow_transport, "install"), \
                patch.object(support, "stop_home", side_effect=AssertionError("survivor")) as stop:
            try:
                with self.assertRaises(BaseExceptionGroup):
                    case.run(unittest.TestResult())
                self.assertEqual(stop.call_count, 2)
                self.assertTrue(case.root.exists())
                self.assertFalse(case._cleanups)
            finally:
                with patch.object(support, "stop_home"):
                    support.cleanup_homes(case.root, (case.box_home, case.local_home))


class NodeCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        home, mac = root / "box-a", root / "box-a/mac"
        mac.mkdir(parents=True)

        class Probe(node.RemoteNodeTests):
            pass

        Probe.root = root
        Probe.temporary = temporary
        Probe.homes = [home, mac]
        Probe.mounts = ["/usr/local/bin", "/root"]
        self.case = Probe("test_no_identity_installs_files_and_later_key_starts_supervisor")
        self.case.home, self.case.mac = home, mac
        self.fixture = Probe

    def test_node_attempts_every_home_when_first_has_a_survivor(self) -> None:
        with patch.object(support, "stop_home", side_effect=[AssertionError("survivor"), None]) as stop, \
                patch.object(node, "stop_home", create=True, side_effect=stop):
            with self.assertRaises(Exception):
                self.case.stop_supervisor()
        self.assertEqual([call.args[0] for call in stop.call_args_list],
                         [self.case.home, self.case.mac])
        self.assertTrue(self.fixture.root.exists())

    def test_node_class_preserves_tree_and_mounts_when_any_home_survives(self) -> None:
        with patch.object(support, "stop_home", side_effect=[None, AssertionError("survivor")]) as stop, \
                patch.object(node, "command") as command:
            error = None
            try:
                self.fixture.cleanup()
            except Exception as caught:
                error = caught
        self.assertTrue(self.fixture.root.exists())
        self.assertIsInstance(error, ExceptionGroup)
        self.assertEqual([call.args[0] for call in stop.call_args_list], self.fixture.homes)
        command.assert_not_called()

    def test_interrupt_during_node_cleanup_still_attempts_the_second_home(self) -> None:
        with patch.object(support, "stop_home", side_effect=[KeyboardInterrupt(), None]) as stop:
            with self.assertRaises(BaseExceptionGroup):
                self.case.stop_supervisor()
        self.assertEqual([call.args[0] for call in stop.call_args_list], self.fixture.homes)
        self.assertTrue(self.fixture.root.exists())

    def test_successful_node_cleanup_precedes_unmount_and_deletion(self) -> None:
        calls: list[Path | str] = []

        def stop(home: Path, processes: tuple[object, ...] = ()) -> None:
            self.assertTrue(self.fixture.root.exists())
            calls.append(home)

        with patch.object(support, "stop_home", side_effect=stop), \
                patch.object(node, "command", side_effect=lambda command, target: calls.append(target)):
            self.fixture.cleanup()
        self.assertEqual(calls, [self.case.home, self.case.mac, "/root", "/usr/local/bin"])
        self.assertFalse(self.fixture.root.exists())

    def test_node_interrupt_runs_registered_home_cleanup_once(self) -> None:
        def interrupt() -> None:
            raise KeyboardInterrupt("fixture probe")

        self.case.__unittest_skip__ = False
        self.case.setUp = lambda: self.case.addCleanup(self.case.stop_supervisor)
        setattr(self.case, self.case._testMethodName, interrupt)
        with patch.object(support, "stop_home") as stop:
            with self.assertRaises(KeyboardInterrupt):
                self.case.run(unittest.TestResult())
        self.assertEqual([call.args[0] for call in stop.call_args_list],
                         [self.case.home, self.case.mac])
        self.assertEqual(self.fixture.homes, [])
