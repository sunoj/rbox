# Pressure reclamation through generated hourly and admission routines in fake homes.
# Reuses terminal task fixtures and fake disk probes; never contacts a build box.
import fcntl
from contextlib import closing
import json
import sqlite3
import subprocess
import time
from pathlib import Path

from clean_support import CleanFixture
from rbox.clean import reclamation
import test_task_work_clean


class TaskWorkPressureTests(CleanFixture):
    task = test_task_work_clean.TaskWorkCleanTests.task

    def recent(self, number: int, state: str = "SUCCEEDED", *, acked: bool = True) -> Path:
        path = self.task(number, state, acked=acked)
        stamp = int(time.time()) - number * 60
        self.age(path, stamp)
        self.age(self.root / "inbox/objects" / path.name, stamp)
        return path

    def disk(self, paths: list[Path], free: int = 80) -> None:
        body = f"free={free}\n"
        for path in paths:
            body += f'[[ -d "{path}" ]] || free=$((free + 40))\n'
        self.tool("df", body + "printf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
                  "fixture 1000 200 %s 20%% /\\n' \"$free\"\n")

    def run_reclamation(self, shared: bool = False, protect: str = "",
                        dry_run: bool = False) -> subprocess.CompletedProcess[str]:
        source = reclamation.script("box-a", 100, already_locked=shared, protect=protect,
                                    dry_run=dry_run)
        return subprocess.run(["/bin/bash"], input=source, env=self.env, text=True,
                              capture_output=True, timeout=20)

    def test_oldest_first_stops_at_headroom_before_touching_targets(self) -> None:
        for shared in (False, True):
            with self.subTest(admission=shared):
                paths = [self.recent(number + 10 * shared) for number in (1, 2, 3)]
                target = self.root / "target/demo"
                if not target.exists():
                    self.directory("target/demo")
                self.age(target, int(time.time()))
                self.disk(paths)
                result = self.run_reclamation(shared)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(paths[0].exists())
                self.assertFalse(paths[1].exists())
                self.assertFalse(paths[2].exists())
                self.assertTrue(target.exists())
                self.assertLess(result.stdout.index(paths[2].name), result.stdout.index(paths[1].name))
                self.assertIn("GiB, pressure)", result.stdout)
                for path in paths:
                    self.assertTrue((self.root / "inbox/objects" / path.name / "result.json").exists())

    def test_pressure_retains_unacknowledged_locked_unknown_running_and_incoming(self) -> None:
        kept = [self.recent(1, acked=False), self.recent(2), self.recent(3, "UNKNOWN"),
                self.recent(4, "RUNNING"), self.recent(5)]
        eligible = self.recent(6)
        self.disk([eligible])
        with (self.root / "inbox/objects" / kept[1].name / "log").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_reclamation(True, str(kept[-1]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in kept))
        self.assertFalse(eligible.exists())

    def test_malformed_journal_row_retains_work_and_does_not_fail_admission(self) -> None:
        path = self.recent(40)
        self.disk([path])
        connection = sqlite3.connect(self.root / "inbox/tasks.sqlite")
        connection.execute("ALTER TABLE tasks RENAME COLUMN digest TO lost")
        connection.commit()
        connection.close()
        result = self.run_reclamation(True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())

    def test_pressure_retains_unsupported_spec_and_reclaims_valid_task(self) -> None:
        bad, good = self.recent(40), self.recent(41)
        self.disk([good])
        with closing(sqlite3.connect(self.root / "inbox/tasks.sqlite")) as connection, connection:
            raw = json.loads(connection.execute('SELECT spec FROM tasks WHERE id=?',
                                                (bad.name,)).fetchone()[0])
            raw['version'] = 2
            connection.execute('UPDATE tasks SET spec=? WHERE id=?', (json.dumps(raw), bad.name))
        result = self.run_reclamation(True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(bad.exists())
        self.assertFalse(good.exists())
        self.assertEqual(result.stderr, '')

    def test_healthy_floor_preserves_recent_work(self) -> None:
        paths = [self.recent(1), self.recent(2)]
        self.disk(paths, free=100)
        result = self.run_reclamation()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in paths))

    def test_target_eviction_continues_to_headroom_after_work_crosses_floor(self) -> None:
        path = self.recent(1)
        target = self.directory("target/demo")
        self.age(target, int(time.time()))
        self.disk([path, target])
        result = self.run_reclamation()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(target.exists())
        self.assertLess(result.stdout.index(path.name), result.stdout.index(str(target)))

    def test_dry_run_estimates_headroom_without_removal(self) -> None:
        paths = [self.recent(number) for number in (1, 2, 3)]
        self.disk(paths)
        self.tool("du", "printf '40\\tfixture\\n'\n")
        result = self.run_reclamation(dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in paths))
        self.assertEqual(result.stdout.count("would remove task-work/"), 2)
