# Cache lifetime parsing, CLI propagation and frozen durable requests.
# Uses synthetic configuration, temporary journals and substituted runners only.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import cli, config, jobs, pick, runner, transfer
from rbox.scheduling import records
from rbox.tasks import snapshot
from rbox.tasks.model import Spec


class CacheTtlTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_duration_syntax_defaults_and_invalid_values(self) -> None:
        for value, seconds in (("7d", 604800), ("2h", 7200), ("0d", 0), ("0h", 0)):
            self.assertEqual(config.parse_cache_ttl(value), seconds)
        self.assertEqual(config.parse_scheduling({}, {"box-a"}).cache_ttl, 86400)
        self.assertEqual(config.parse_scheduling({"cache_ttl": "3h"}, {"box-a"}).cache_ttl, 10800)
        for value in ("-1d", "1.5h", "7", "7D", "1w", "", None, 7, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.parse_cache_ttl(value)

    def test_finish_merges_expiry_by_max_and_removes_tmp_on_every_exit(self) -> None:
        root = self.root / ".rbox"
        job = root / "jobs" / ("a" * 32)
        job.mkdir(parents=True)
        (job / "directory").write_text(str(self.root))
        (job / "log").write_text("keep")
        for now, ttl, code, expires in ((100, 1000, 0, 1100), (200, 0, 17, 1100),
                                         (300, 2000, 143, 2300)):
            (job / "tmp").mkdir()
            (job / "tmp/data").write_text("discard")
            with patch.object(records.time, "time", return_value=now):
                records.finish(root, job.name, "demo", code, ttl)
            record = records.read(root / "warm/demo")
            self.assertEqual(record["expires"], expires)
            self.assertEqual(record["finished"], now)
            self.assertFalse((job / "tmp").exists())
            self.assertEqual((job / "log").read_text(), "keep")

    def test_legacy_spec_uses_one_day_and_new_spec_round_trips(self) -> None:
        spec = Spec("a" * 32, "box-a", "builder", "demo", "b" * 40,
                    ("true",), (), 1, "c" * 64, 0, 1024, cache_ttl=3600)
        self.assertEqual(Spec.decode(spec.encode()).cache_ttl, 3600)
        raw = json.loads(spec.encode())
        del raw["cache_ttl"]
        self.assertEqual(Spec.decode(json.dumps(raw)).cache_ttl, 86400)
        for value in (-1, True, "7d"):
            raw["cache_ttl"] = value
            with self.assertRaises(ValueError):
                Spec.decode(json.dumps(raw))

    def test_default_finish_reclaims_tmp_and_records_expiry(self) -> None:
        root = self.root / ".rbox"
        job = root / "jobs" / ("a" * 32)
        (job / "tmp").mkdir(parents=True)
        (job / "directory").write_text(str(self.root))
        with patch.object(records.time, "time", return_value=100):
            records.finish(root, job.name, "demo", 17)
        self.assertFalse((job / "tmp").exists())
        self.assertEqual(records.read(root / "warm/demo")["expires"], 86500)

    def test_tmp_symlink_cannot_delete_an_outside_directory(self) -> None:
        outside = self.root / "keep"
        outside.mkdir()
        (outside / "data").write_text("keep")
        root = self.root / ".rbox"
        job = root / "jobs" / ("a" * 32)
        job.mkdir(parents=True)
        (job / "tmp").symlink_to(outside)
        records.remove_tmp(root, job.name)
        self.assertEqual((outside / "data").read_text(), "keep")
        self.assertTrue((job / "tmp").is_symlink())

    def test_submit_freezes_override_or_configured_default_and_box_floor(self) -> None:
        box = replace(self.box, min_free_gib=3, scheduling=config.Scheduling(cache_ttl=7200))

        def run(command: list[str], **kwargs: object) -> runner.Result:
            if "--show-toplevel" in command:
                return runner.Result(0, str(self.root).encode())
            return runner.Result(0, b"" if "ls-files" in command else b"b" * 40)

        for value, expected in ((None, 7200), ("0h", 0), ("7d", 604800)):
            with patch.object(snapshot.runner, "run", side_effect=run), \
                 patch.object(snapshot.scheduling, "repo_key", return_value="demo"), \
                 patch.object(snapshot, "freeze_inputs"), patch.object(snapshot, "runtime"), \
                 patch.object(snapshot.protocol, "freeze", return_value=None):
                key = snapshot.create(box, str(self.root), ["true"], env=[], jobs_count=None,
                                      untracked=False, cache_ttl=value)
            stored = snapshot.journal().get(key).spec
            self.assertEqual(stored.cache_ttl, expected)
            self.assertEqual(stored.min_free_kib, 3 * 1024 ** 2)
            self.assertEqual(Spec.decode((snapshot.task_directory(key) / "spec.json").read_bytes()), stored)

    def test_cli_propagates_ttl_and_rejects_invalid_exec_before_sync(self) -> None:
        with patch.object(jobs, "start", return_value="a" * 32) as start, \
             patch.object(transfer, "sync", return_value="~/tree"), \
             patch.object(jobs, "follow", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["run", "box-a", "--cache-ttl", "7d", "--", "true"]), 0)
            self.assertEqual(start.call_args.kwargs["cache_ttl"], "7d")
            self.assertEqual(cli.main(["exec", "box-a", str(self.root),
                                       "--cache-ttl", "0d", "--", "true"]), 0)
            self.assertEqual(start.call_args.kwargs["cache_ttl"], "0d")
        with patch.object(snapshot, "create", return_value="a" * 32) as create, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["submit", "box-a", str(self.root),
                                       "--cache-ttl", "1d", "--", "true"]), 0)
            self.assertEqual(create.call_args.kwargs["cache_ttl"], "1d")
        with patch.object(transfer, "sync") as sync, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["exec", "box-a", str(self.root),
                                       "--cache-ttl", "bad", "--", "true"]), 1)
        sync.assert_not_called()

    def test_per_box_floor_overrides_fleet_floor_in_pick_and_config(self) -> None:
        config.config_path().write_text('[scheduling]\nmin_free_gib=10\ncache_ttl="2h"\n'
                                        '[[box]]\nname="box-a"\n'
                                        '[[box]]\nname="box-b"\nmin_free_gib=3\n')
        boxes = config.load()
        self.assertEqual([box.free_floor_gib for box in boxes], [10, 3])
        with contextlib.redirect_stderr(io.StringIO()):
            ranked = pick.rank(boxes, self.peers,
                               lambda box, peer: pick.Sample(False, True, 0, 3 * 1024 ** 2))
        self.assertEqual([box.name for box in ranked], ["box-b"])
        self.assertEqual(config.parse_box({"name": "box-a", "min_free_gib": 0}).free_floor_gib, 0)
        for value in (-1, True, "3", None):
            with self.assertRaises(ValueError):
                config.parse_box({"name": "box-a", "min_free_gib": value})
