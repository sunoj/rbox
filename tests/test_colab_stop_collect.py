# `rbox stop` copies what the runtime's tasks left on its disk before destroying it (#54).
# Completed logs pulled to their terminal size are then served without any transport.
import base64
import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from rbox import cli, config
from rbox.colab import collect, session, stop
from rbox.task_logs import collect_log
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import colab_fakes
import test_core

LOG = b"compiled\ntests passed\n"


class ColabStopCollectTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        binaries = colab_fakes.install(self.root)
        env = patch.dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}",
                         COLAB_FAKE_ROOT=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.box = config.load()[0]

    def task(self, number: int, state: str, runtime: str = "runtime-one") -> str:
        key = f"{number:032x}"
        package = snapshot.task_directory(key) / "payload.tar"
        durable_write(package, b"payload")
        spec = Spec(key, self.box.name, "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        database = snapshot.journal()
        database.accept(spec, digest(package), "LOCAL_PENDING")
        database.update(key, state=state, binding=json.dumps([runtime, ""]), command_exit=0)
        return key

    def remote_log(self, key: str, offset: int) -> dict[str, object]:
        data = LOG[offset:]
        return {"state": "SUCCEEDED", "log": base64.b64encode(data).decode(), "offset": offset,
                "next_offset": offset + len(data), "log_size": len(LOG)}

    def test_completed_log_pulled_once_is_served_without_the_box(self) -> None:
        key = self.task(1, "SUCCEEDED")
        with patch.object(client, "remote_for"), \
                patch("rbox.task_logs.inspect_log", side_effect=lambda r, k, o, d: self.remote_log(k, o)):
            self.assertEqual(collect_log(key), LOG)
        with patch.object(client, "remote_for", side_effect=AssertionError("box contacted")):
            self.assertEqual(collect_log(key), LOG)
        (snapshot.task_directory(key) / "collected.log").write_bytes(b"tampered")
        with patch.object(client, "remote_for", side_effect=RuntimeError("box identity changed")), \
                self.assertRaisesRegex(RuntimeError, "identity changed"):
            collect_log(key)

    def test_stop_collects_this_runtimes_tasks_first_and_names_unfinished_ones(self) -> None:
        colab_fakes.runtime(self.box)
        done, running = self.task(1, "SUCCEEDED"), self.task(2, "RUNNING")
        old, pending = self.task(3, "FAILED", "gone"), self.task(4, "LOCAL_PENDING")
        observed, collected = [], []
        out = io.StringIO()
        with patch.object(client, "observe", side_effect=lambda k, w, t: observed.append(k)), \
                patch.object(client, "collect", side_effect=lambda k: collected.append(k)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(["stop", self.box.name]), 0)
        self.assertEqual((observed, collected), ([running, pending], [done]))
        self.assertIn(f"stopping destroys unfinished tasks: {running}", out.getvalue())
        self.assertNotIn(old, out.getvalue())
        self.assertIn("Colab runtime stopped", out.getvalue())

    def test_stop_refuses_when_the_runtime_changed_during_collection(self) -> None:
        colab_fakes.runtime(self.box)

        def replace(box: config.Box, endpoint: str) -> list[str]:
            state = session.directory(box.name) / "sessions.json"
            state.write_text(json.dumps({box.machine: {"endpoint": "runtime-two"}}))
            return []
        out = io.StringIO()
        with patch.object(stop, "collect", side_effect=replace), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(["stop", self.box.name]), 1)
        self.assertIn("changed while its tasks were collected", out.getvalue())
        self.assertFalse([row for row in colab_fakes.calls(self.root, "colab cli") if "stop" in row])

    def test_binding_of_another_runtime_is_not_current(self) -> None:
        self.assertTrue(collect.current('["runtime-one", ""]', "runtime-one"))
        for binding in ('["runtime-two", ""]', "", "{}", "[]"):
            self.assertFalse(collect.current(binding, "runtime-one"))


if __name__ == "__main__":
    unittest.main()
