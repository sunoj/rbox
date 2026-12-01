# Remote-only completion push tests using real HTTP sockets and isolated task homes.
# Exercises detached delivery, unavailable receivers and lost durable acknowledgements.
import json
import os
import platform
import socket
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path

import remote_tasks
from process_support import FixtureCase
from rbox.results import server
from rbox.tasks.store import Store


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteResults(FixtureCase):
    install_transport = remote_tasks.RemoteTasks.install_transport
    command = remote_tasks.RemoteTasks.command
    prepare_tree = remote_tasks.RemoteTasks.prepare_tree
    commit = remote_tasks.RemoteTasks.commit
    submit = remote_tasks.RemoteTasks.submit

    def setUp(self) -> None:
        remote_tasks.RemoteTasks.setUp(self)
        self.tasks = self.local_home / "state/rbox/tasks"
        self.http = server.Server(("127.0.0.1", 0), self.tasks)
        self.port = self.http.server_port
        self.start_receiver()
        settings = self.local_home / "state/rbox/results/endpoint.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"url": f"http://127.0.0.1:{self.port}/rbox-results"}))

    def start_receiver(self) -> None:
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)

    def until(self, predicate: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 40
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Completion delivery did not converge within 40s")
            threading.Event().wait(0.1)

    def delivered(self, task: str) -> bool:
        path = self.box_home / ".rbox/inbox/objects" / task / "result-delivery.json"
        return path.exists() and json.loads(path.read_text()).get("acked") is True

    def test_detached_worker_pushes_failed_result_and_full_log_without_polling(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, "python3", "-c", "print('x' * 150000); raise SystemExit(7)")
        self.command("resume", task).check()
        self.until(lambda: self.delivered(task))
        record = Store(self.tasks / "tasks.sqlite").get(task)
        self.assertEqual((record.state, record.command_exit), ("FAILED", 7))
        self.assertEqual((self.tasks / "objects" / task / "collected.log").read_bytes(),
                         b"x" * 150000 + b"\n")
        (self.tools / "tailscale").write_text("#!/bin/sh\nexit 255\n")
        observed = self.command("task", task, "--wait", "--timeout", "1")
        self.assertEqual(observed.code, 7)
        self.assertEqual(json.loads(observed.stdout)["observation"], "local")

    def test_unavailable_receiver_retries_delivery_without_rerunning_command(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)
        tree = self.prepare_tree()
        task = self.submit(tree, "sh", "-c", 'echo once >> "$HOME/invocations"; echo done')
        self.command("resume", task).check()
        control = self.box_home / ".rbox/inbox/objects" / task / "result-delivery.json"
        self.until(lambda: control.exists() and json.loads(control.read_text()).get("attempts", 0) > 0)
        self.http = server.Server(("127.0.0.1", self.port), self.tasks)
        self.start_receiver()
        self.until(lambda: self.delivered(task))
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")
        self.assertEqual(Store(self.tasks / "tasks.sqlite").get(task).state, "SUCCEEDED")

    def test_lost_ack_retries_original_result_without_duplicate_log(self) -> None:
        dropped: list[bool] = []

        class LostAck(server.Handler):
            def receipt(self, value: dict[str, object]) -> None:
                if value.get("complete") and not dropped:
                    dropped.append(True)
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                super().receipt(value)

        self.http.RequestHandlerClass = LostAck
        tree = self.prepare_tree()
        task = self.submit(tree, "sh", "-c", 'echo once >> "$HOME/invocations"; echo result')
        self.command("resume", task).check()
        self.until(lambda: self.delivered(task))
        self.assertTrue(dropped)
        self.assertEqual((self.box_home / "invocations").read_text(), "once\n")
        self.assertEqual((self.tasks / "objects" / task / "collected.log").read_bytes(), b"result\n")


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
