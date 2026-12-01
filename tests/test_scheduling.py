# Affinity, configuration and CLI wiring regressions using fixture boxes.
# Uses unittest and the runner seam; never contacts a remote host.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import clean, cli, config, ensure, jobs, pick, runner, scheduling, transfer
from rbox.remote import Remote
import test_core


class SchedulingTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_warm_busy_box_wins_within_budget_and_falls_back_beyond_it(self) -> None:
        boxes = [self.box, config.parse_box({"name": "box-b", "priority": 10})]
        for wait, expected in ((1199, "box-a"), (1200, "box-a"), (1201, "box-b"), (-1, "box-b")):
            samples = {"box-a": pick.Sample(True, True, 2, 10 * 1024 * 1024, True, wait),
                       "box-b": pick.Sample(False, True, 0, 10 * 1024 * 1024)}
            with contextlib.redirect_stderr(io.StringIO()):
                ranked = pick.rank(boxes, self.peers, lambda box, peer: samples[box.name], repo="demo")
            self.assertEqual(ranked[0].name, expected)

    def test_preferred_box_is_used_but_warmth_and_wait_budget_take_precedence(self) -> None:
        settings = config.Scheduling(30, 10, {"demo": "box-b"})
        boxes = [replace(self.box, scheduling=settings),
                 replace(config.parse_box({"name": "box-b"}), scheduling=settings)]
        for warm, wait, expected in ((False, 20, "box-b"), (True, 20, "box-a"), (False, 31, "box-a")):
            samples = {"box-a": pick.Sample(False, True, 0, 10 * 1024 * 1024, warm),
                       "box-b": pick.Sample(True, True, 1, 10 * 1024 * 1024, False, wait)}
            with contextlib.redirect_stderr(io.StringIO()):
                ranked = pick.rank(boxes, self.peers, lambda box, peer: samples[box.name], repo="demo")
            self.assertEqual(ranked[0].name, expected)

    def test_config_defaults_validation_and_repository_normalization(self) -> None:
        self.assertEqual(self.box.scheduling, config.Scheduling())
        self.assertEqual(self.box.scheduling.target_cap_gib, 60)
        config.config_path().write_text('[scheduling]\nwait_budget=60\nmin_free_gib=12\ntarget_cap_gib=16\n'
                                      '[scheduling.preferred]\ndemo="box-a"\n[[box]]\nname="box-a"\n')
        self.assertEqual(config.load()[0].scheduling, config.Scheduling(60, 12, {"demo": "box-a"}, 16))
        for raw in ({"wait_budget": True}, {"wait_budget": -1}, {"min_free_gib": "10"},
                    {"preferred": {"demo": "box-b"}}, {"preferred": {"../demo": "box-a"}},
                    {"preferred": {"demo": []}}, {"preferred": []}, {"target_cap_gib": True},
                    {"target_cap_gib": 0}, {"target_cap_gib": -1}, {"target_cap_gib": "20"},
                    {"target_cap_gib": 1.5}):
            with self.assertRaises(ValueError):
                config.parse_scheduling(raw, {"box-a"})
        self.assertEqual(config.repo_name("/tmp/demo/"), "demo")
        self.assertEqual(config.repo_name("."), config.repo_name(str(config.Path.cwd())))

    def test_repository_target_caps_override_the_default_and_are_validated(self) -> None:
        config.config_path().write_text('[scheduling.target_caps]\ndemo=12\n[[box]]\nname="box-a"\n')
        settings = config.load()[0].scheduling
        self.assertEqual(settings.target_cap_for("demo"), 12)
        self.assertEqual(settings.target_cap_for("other"), 60)
        for caps in ([], {"../demo": 12}, {"demo": True}, {"demo": 0}, {"demo": -1},
                     {"demo": "12"}, {"demo": 1.5}, {"demo": {"target_cap_gib": 12}}):
            with self.subTest(caps=caps), self.assertRaises(ValueError):
                config.parse_scheduling({"target_caps": caps}, {"box-a"})

    def test_sync_and_run_apply_repo_override_to_maintenance_and_admission(self) -> None:
        box = replace(self.box, scheduling=config.Scheduling(target_caps={"demo": 12}))
        remote = Remote(box)
        job = "a" * 32
        with patch.object(jobs, "require", return_value="stamp"), patch.object(
                jobs.uuid, "uuid4") as uuid, patch.object(remote, "execute",
                return_value=runner.Result(0, job.encode())) as run:
            uuid.return_value.hex = job
            jobs.start(remote, ["true"], repo="demo")
        scripts = [run.call_args.kwargs["data"].decode(),
                   transfer.checkout("~/tree", "a" * 40, box=box, repo="demo")]
        for script in scripts:
            self.assertIn('prepare demo 12582912 10485760', script)
            self.assertIn('check demo 12582912 0', script)
            self.assertLess(script.index('prepare demo'), script.index('register waiter'))

    def test_directory_repo_keys_by_git_common_dir_outside_the_work_tree(self) -> None:
        worktree = self.root / "worktrees/project/feature-branch/crate"
        worktree.mkdir(parents=True)
        cases = ((runner.Result(0, b"/srv/project/.git\n"), "project"),
                 (runner.Result(0, b".git\n"), "crate"),
                 (runner.Result(128, stderr=b"fatal: not a git repository"), "crate"),
                 (runner.CommandTimeout("git", 10, runner.Result(1)), "crate"),
                 (OSError("git not found"), "crate"))
        for outcome, expected in cases:
            with self.subTest(expected=expected), patch.object(scheduling.Path, "cwd", return_value=worktree), patch.object(
                    runner, "run", side_effect=[outcome]) as run:
                self.assertEqual(scheduling.directory_repo("~"), expected)
            self.assertEqual(run.call_args.args[0], ["git", "rev-parse", "--git-common-dir"])
            self.assertEqual(run.call_args.kwargs["cwd"], worktree)
        with patch.object(runner, "run") as run:
            self.assertEqual(scheduling.directory_repo("~/.rbox/work/demo/" + "a" * 40), "demo")
            self.assertEqual(scheduling.directory_repo("~/.rbox/work/demo/" + "a" * 40 + "-" + "b" * 12), "demo")
        run.assert_not_called()

    def test_flat_work_directory_keys_by_the_local_repository_or_warns(self) -> None:
        local = runner.Result(0, b"/srv/project/.git\n")
        with patch.object(runner, "run", return_value=local), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(scheduling.directory_repo("~/.rbox/work/project"), "project")
        self.assertEqual(stderr.getvalue(), "")
        flat = "~/.rbox/work/merged-branch"
        with patch.object(runner, "run", return_value=local), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(scheduling.directory_repo(flat), "project")
        self.assertIn("keyed by the local repository project", stderr.getvalue())
        self.assertEqual(stderr.getvalue().count("\n"), 1)
        with patch.object(runner, "run", return_value=runner.Result(128)), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(scheduling.directory_repo(flat), "merged-branch")
        self.assertIn("flat --dir ~/.rbox/work/merged-branch", stderr.getvalue())
        self.assertIn("cold target ~/.rbox/target/merged-branch", stderr.getvalue())

    def test_every_command_keys_a_path_by_its_main_repository(self) -> None:
        cases = ((self.root / "worktrees/project/feature-branch", b"/srv/project/.git\n", "project"),
                 (self.root / "checkout", b".git\n", "checkout"))
        for directory, common, expected in cases:
            directory.mkdir(parents=True)
            git = {("git", "rev-parse", "--git-common-dir"): runner.Result(0, common),
                   ("git", "rev-parse", "--show-toplevel"): runner.Result(0, str(directory).encode()),
                   ("git", "rev-parse", "HEAD"): runner.Result(0, b"a" * 40)}
            with self.subTest(expected=expected), patch.object(
                    runner, "run", side_effect=lambda argv, **_: git.get(tuple(argv), runner.Result(0))
            ), patch.object(scheduling.Path, "cwd", return_value=directory):
                self.assertEqual(self.picker_keys(directory), {expected})
                self.assertEqual(self.dispatch_keys(directory), {expected})

    def picker_keys(self, directory: config.Path) -> set[str]:
        keys = set()
        for arguments in (["run", "auto", "--", "true"], ["run", "auto", "--repo", str(directory), "--", "true"],
                          ["sync", "auto", str(directory)], ["exec", "auto", str(directory), "--", "true"],
                          ["pick", "--repo", str(directory)]):
            with patch.object(cli, "status", return_value=self.peers), patch.object(pick, "status", return_value=self.peers), patch.object(
                    pick, "rank", return_value=[self.box]) as rank, patch.object(
                    cli, "dispatch", return_value=0), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(arguments), 0)
            keys.add(rank.call_args.kwargs["repo"])
        return keys

    def dispatch_keys(self, directory: config.Path) -> set[str]:
        keys = set()
        with patch.object(clean, "run", return_value=0) as run:
            self.assertEqual(cli.main(["clean", "box-a", "--repo", str(directory)]), 0)
        keys.add(run.call_args.kwargs["repo"])
        with patch.object(jobs, "start", return_value="a" * 32) as start, patch.object(
                transfer, "sync", return_value="~/tree"), patch.object(jobs, "follow", return_value=0), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["exec", "box-a", str(directory), "--", "true"]), 0)
        keys.add(start.call_args.kwargs["repo"])
        with patch.object(transfer, "require", return_value="stamp"), \
                patch.object(transfer, "send_payload") as send, \
                patch.object(transfer, "prepare_bundle"), patch.object(transfer.submodules, "prepare"), \
                patch.object(runner, "pipeline", return_value=runner.Result(0)):
            destination = transfer.sync(Remote(self.box), str(directory))
        keys.add(send.call_args.kwargs["repo"])
        keys.add(destination.split("/")[3])
        return keys

    def test_affinity_probe_uses_runner_and_cli_passes_normalized_repo(self) -> None:
        response = f"1\n2\n4\n{10 * 1024 * 1024}\n{ensure.stamp(self.box)}\n"
        response += json.dumps({"warm": True, "wait": 300}) + "\n"
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", side_effect=[runner.Result(0), runner.Result(0, response.encode())]
        ) as run:
            self.assertEqual(pick.probe(self.box, self.peers[0], "/tmp/demo"),
                             pick.Sample(True, True, 0.5, 10 * 1024 * 1024, True, 300))
        self.assertIn("snapshot demo", run.call_args.kwargs["data"].decode())
        with patch.object(pick, "status", return_value=self.peers), patch.object(
            pick, "rank", return_value=[self.box]
        ) as rank, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["pick", "--repo", "/tmp/demo"]), 0)
        self.assertEqual(rank.call_args.kwargs["repo"], "demo")

    def test_run_and_sync_admission_follow_lock_and_precede_work(self) -> None:
        remote = Remote(self.box)
        job = "a" * 32
        with patch.object(jobs, "require", return_value="stamp"), patch.object(
            jobs.uuid, "uuid4"
        ) as uuid, patch.object(remote, "execute", return_value=runner.Result(0, job.encode())) as run:
            uuid.return_value.hex = job
            jobs.start(remote, ["printf", "%s", "literal $(true)"], repo="demo")
        script = run.call_args.kwargs["data"].decode()
        self.assertLess(test_core.job_lock_end(self, script, 3600), script.index("disk_free()"))
        self.assertLess(script.index("disk_free()"), script.index("nohup"))
        self.assertIn('CARGO_TARGET_DIR="$HOME"/.rbox/target/demo', script)
        script = transfer.checkout("~/.rbox/work/demo/" + "a" * 40, "a" * 40, box=self.box, repo="demo")
        self.assertLess(test_core.job_lock_end(self, script, 3600), script.index("disk_free()"))
        self.assertLess(script.index("disk_free()"), script.index("sync_idle_seconds="))
        self.assertIn("protected_repo=demo", script)
        self.assertIn("repo_scope=", script)

    def test_ensure_provisions_and_probes_zigbuild_as_build_user(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[runner.Result(0), runner.Result(0, b"ensure complete\n")]) as run, contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote)
        script = run.call_args.kwargs["data"].decode()
        self.assertIn("python3-venv", script)
        self.assertLess(script.index('runuser -u "$user"'), script.index("pip install"))
        self.assertLess(script.index("pip install"), script.index("cargo zigbuild --version"))
        self.assertIn('"$CARGO_HOME/bin/cargo-zigbuild"', script)
        self.assertIn("zig version", script)

    def test_auto_run_sync_and_exec_pass_repository_to_picker(self) -> None:
        for arguments in (["run", "auto", "--repo", "/tmp/demo", "--", "true"],
                          ["sync", "auto", "/tmp/demo"], ["exec", "auto", "/tmp/demo", "--", "true"]):
            with patch.object(cli, "status", return_value=self.peers), patch.object(
                pick, "rank", return_value=[self.box]
            ) as rank, patch.object(cli, "dispatch", return_value=0):
                self.assertEqual(cli.main(arguments), 0)
            self.assertEqual(rank.call_args.kwargs, {"repo": "demo"})
