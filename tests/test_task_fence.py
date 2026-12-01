# Mixed-client binding and two-process upload/discard fence regressions.
# Uses archived b94f9e1 Store code, temporary SQLite journals and stdlib multiprocessing.
import importlib.util
import multiprocessing
import unittest
from multiprocessing.connection import Connection
from multiprocessing.synchronize import Event
from pathlib import Path

from rbox import runner, task_admin
from rbox.tasks.model import Record
from rbox.tasks.store import Store
import test_task_admin

KEY = test_task_admin.KEY


def compete(path: Path, record: Record, operation: str, start: Event, pipe: Connection) -> None:
    database = Store(path)
    pipe.send("ready")
    if not start.wait(10):
        raise RuntimeError("Race did not start")
    pipe.send("contending")
    try:
        if operation == "discard":
            task_admin.discard(database, record.spec.id)
        else:
            database.begin_delivery(record)
        pipe.send(("won", ""))
    except ValueError as error:
        pipe.send(("refused", str(error)))
    finally:
        pipe.close()


class TaskFenceTests(unittest.TestCase):
    def setUp(self) -> None:
        test_task_admin.TaskAdminTests.setUp(self)

    def test_main_client_binding_after_migration_refuses_discard_and_rebind(self) -> None:
        source = runner.run(["git", "show", "b94f9e1:rbox/tasks/store.py"],
                            cwd=Path(__file__).resolve().parents[1])
        archived = Path(__file__).with_name("fixtures") / "task-store-main.txt"
        if source.code == 0:
            self.assertEqual(source.stdout, archived.read_bytes())
        path = self.root / "main_store.py"
        # Durable remote payloads contain a depth-one checkout without the historical commit.
        path.write_bytes(source.stdout if source.code == 0 else archived.read_bytes())
        module_spec = importlib.util.spec_from_file_location("main_store_fixture", path)
        assert module_spec is not None and module_spec.loader is not None
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        for after_rebind in (False, True):
            with self.subTest(after_rebind=after_rebind):
                if after_rebind:
                    self.database.update(KEY, binding="", generation="")
                    self.database.bind(KEY, "new identity", "boot-b")
                    task_admin.rebind(self.database, KEY, self.other)
                module.Store(self.database.path).bind(KEY, "identity", "boot-a")
                record = Store(self.database.path).get(KEY)
                self.assertTrue(record.binding)
                self.assertFalse(record.delivery_attempted)
                self.assertFalse(record.fenced)
                # Retrying with the new client must not certify an older client's binding.
                self.database.bind(KEY, "identity", "boot-a")
                with self.assertRaisesRegex(ValueError, "unknown"):
                    task_admin.discard(self.database, KEY)
                target = self.box if after_rebind else self.other
                with self.assertRaisesRegex(ValueError, "unknown"):
                    task_admin.rebind(self.database, KEY, target)

    def test_two_process_discard_and_begin_delivery_have_exactly_one_winner(self) -> None:
        context = multiprocessing.get_context("spawn")
        start = context.Event()
        record = self.database.bind(KEY, "identity", "boot-a")
        processes = []
        pipes = []
        for operation in ("discard", "upload"):
            parent, child = context.Pipe()
            process = context.Process(target=compete,
                                      args=(self.database.path, record, operation, start, child))
            process.start()
            child.close()
            processes.append(process)
            pipes.append(parent)
            self.addCleanup(parent.close)
            self.addCleanup(process.join, 10)
            self.assertTrue(parent.poll(10))
            self.assertEqual(parent.recv(), "ready")
        with self.database.transaction():
            start.set()
            for pipe in pipes:
                self.assertTrue(pipe.poll(10))
                self.assertEqual(pipe.recv(), "contending")
        outcomes = []
        for process, pipe in zip(processes, pipes):
            self.assertTrue(pipe.poll(10))
            outcomes.append(pipe.recv())
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        self.assertCountEqual([result[0] for result in outcomes], ["won", "refused"])
        loser = next(result[1] for result in outcomes if result[0] == "refused")
        self.assertRegex(loser, "unknown|delivery refused")
        current = self.database.get(KEY)
        self.assertNotEqual(current.state == "DISCARDED", current.delivery_attempted)


if __name__ == "__main__":
    unittest.main()
