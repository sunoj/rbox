# Lock timeout diagnostics from live scheduling records, including unknown and stale holders.
# Executes generated shell with isolated Linux adapters and synthetic process identities.
import json
import shlex
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from shell_support import run_script
from rbox import ensure, jobs, runner, scheduling
from rbox.scheduling import records
from rbox.tasks.model import Spec


class LockHolderTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        self.tool("flock", "exit 1\n")
        proc = self.home / "proc/42"
        proc.mkdir(parents=True)
        (proc / "stat").write_text("42 (fixture) " + " ".join(["0"] * 19 + ["live"]))
        source = Path(records.__file__).read_text().replace(
            '/proc/{pid}/stat', str(self.home) + '/proc/{pid}/stat')
        self.record_tool = "rbox_record() { python3 -c " + shlex.quote(source) + ' "$@"; }\n'

    def timeout(self) -> runner.Result:
        with patch.object(scheduling, "record_tool", return_value=self.record_tool):
            script = 'exec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(0)
        return run_script(script, env=self.env)

    def test_frozen_task_validation_does_not_read_relocated_runtime_files(self) -> None:
        spec = Spec("a" * 32, "box-a", "builder", "demo", "b" * 40, ("true",), (),
                    1, "c" * 64, 0, 1)
        with patch.object(scheduling, "record_tool", side_effect=FileNotFoundError("runtime moved")):
            self.assertEqual(Spec.decode(spec.encode()), spec)

    def test_timeout_names_live_sync_task_and_ensure_holders(self) -> None:
        for kind in ("sync", "task", "ensure"):
            key = (kind + "-" if kind != "task" else "") + "a" * 32
            if kind == "task":
                (self.root / "inbox/objects" / key).mkdir(parents=True)
            records.write(self.root, self.root / "holder", {
                "job": key, "repo": "demo", "pid": 42, "identity": "live",
                "started": records.time.time() - 9, "client_host": "box-b",
                "secret": "never-display-this-value"})
            with self.subTest(kind=kind):
                result = self.timeout()
                self.assertEqual(result.code, 75, result.stderr)
                message = result.stderr.decode()
                self.assertIn(f"Lock holder: {kind} {key}", message)
                self.assertIn("PID 42", message)
                self.assertIn("client host box-b", message)
                self.assertIn("age 9s", message)
                self.assertNotIn("never-display", message)
                with self.assertRaises(jobs.LockTimeout) as caught:
                    jobs.check_lock(result, 0)
                self.assertIn(key, str(caught.exception))
                with self.assertRaises(jobs.LockTimeout) as caught:
                    ensure.raise_if_lock_timeout(runner.Result(75, result.stderr), 0)
                self.assertIn(key, str(caught.exception))

    def test_missing_stale_or_invalid_holder_reports_unknown(self) -> None:
        for record in ({}, {"pid": 42, "identity": "stale", "job": "sync-" + "a" * 32},
                       {"pid": 42, "identity": "live", "job": "invalid\nsecret"}):
            (self.root / "holder").write_text(json.dumps(record))
            with self.subTest(record=record):
                message = self.timeout().stderr.decode()
                self.assertIn("Lock holder: unknown", message)
                self.assertNotIn("secret", message)
