# Repository exclusion regressions across configuration, work admission and box selection.
# Uses disposable Git and task state with synthetic boxes and no network transport.
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from rbox import cli, config, fleet, jobs, pick, runner, scheduling, transfer, trust
from rbox.remote import Remote
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32
REFUSAL = "box-a excludes repository demo"
BOXES = '[[box]]\nname = "box-a"\nexclude_repos = ["demo"]\n[[box]]\nname = "box-b"\n'


class ExcludeReposTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.source = self.root / "demo"
        self.source.mkdir()
        runner.run(["git", "init", "-q"], cwd=self.source).check()
        runner.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "--allow-empty", "-qm", "fixture"], cwd=self.source).check()
        config.config_path().write_text(BOXES)
        self.box, self.other = config.load()

    def command(self, *args: str) -> tuple[int, str, str]:
        with (contextlib.redirect_stdout(io.StringIO()) as out,
              contextlib.redirect_stderr(io.StringIO()) as err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def frozen_task(self, box: config.Box) -> None:
        package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(package, b"frozen fixture")
        spec = Spec(KEY, box.name, box.user, "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        snapshot.journal().accept(spec, digest(package), "LOCAL_PENDING")

    def test_all_work_cli_commands_refuse_before_wake(self) -> None:
        for trust_config in ("", 'trust = "low"\nrepos = ["allowed"]\n'):
            settings = BOXES.replace('exclude_repos =', trust_config + 'exclude_repos =')
            config.config_path().write_text(settings)
            for args in (("submit", "box-a", str(self.source), "--", "true"),
                         ("sync", "box-a", str(self.source)),
                         ("exec", "box-a", str(self.source), "--", "true"),
                         ("run", "box-a", "--dir", "~/.rbox/work/demo/checkout", "--", "true")):
                with self.subTest(args=args, config=trust_config), patch("rbox.wake.wake") as wake:
                    self.assertEqual(self.command(*args), (1, "", f"rbox: {REFUSAL}\n"))
                    wake.assert_not_called()

    def test_direct_work_admission_precedes_preparation(self) -> None:
        remote = Remote(self.box)
        checks = ((snapshot.create, (self.box, str(self.source), ["true"]),
                   {"env": [], "jobs_count": None, "untracked": False}),
                  (transfer.sync, (remote, str(self.source)), {}),
                  (jobs.start, (remote, ["true"]), {"repo": "demo"}))
        with patch("rbox.tasks.snapshot.freeze_inputs") as freeze, \
                patch("rbox.transfer.require") as sync_require, patch("rbox.jobs.require") as job_require:
            for action, args, kwargs in checks:
                with self.subTest(action=action.__name__), self.assertRaisesRegex(ValueError, REFUSAL):
                    action(*args, **kwargs)
            freeze.assert_not_called()
            sync_require.assert_not_called()
            job_require.assert_not_called()

    def test_existing_task_cannot_resume_after_config_change(self) -> None:
        config.config_path().write_text(BOXES.replace('exclude_repos = ["demo"]\n', ''))
        self.frozen_task(config.load()[0])
        config.config_path().write_text(BOXES)
        with patch("rbox.remote.Remote.execute") as execute, patch("rbox.wake.wake") as wake:
            self.assertEqual(self.command("resume", KEY), (1, "", f"rbox: {REFUSAL}\n"))
            with self.assertRaisesRegex(ValueError, REFUSAL):
                client.resume(KEY)
            execute.assert_not_called()
            wake.assert_not_called()
        self.assertFalse(snapshot.journal().get(KEY).delivery_attempted)

    def test_resume_cannot_rebind_to_excluded_box(self) -> None:
        self.frozen_task(self.other)
        with self.assertRaisesRegex(ValueError, REFUSAL):
            client.resume(KEY, "box-a")
        self.assertEqual(snapshot.journal().get(KEY).spec.box, "box-b")

    def test_pick_and_auto_skip_excluded_box(self) -> None:
        with patch.object(cli, "status", return_value=self.peers), \
                patch.object(pick, "status", return_value=self.peers), \
                patch.object(pick.State, "is_reset", return_value=False), \
                patch.object(pick, "probe", return_value=pick.Sample(False, True, 0, 10**9)) as probe, \
                patch.object(scheduling, "path_repo", return_value=self.source), \
                patch("rbox.wake.wake") as wake, patch.object(cli, "dispatch", return_value=0):
            for args in (("pick", "--repo", str(self.source)), ("pick",)):
                code, output, errors = self.command(*args)
                self.assertEqual((code, output), (0, "box-b\n"))
                self.assertIn("excludes repository demo", errors)
            for args in (("sync", "auto", str(self.source)),
                         ("exec", "auto", str(self.source), "--", "true"),
                         ("run", "auto", "--repo", "demo", "--", "true")):
                self.assertEqual(self.command(*args)[0], 0)
                wake.assert_called_with(self.other, args[0])
            self.assertEqual([call.args[0].name for call in probe.call_args_list], ["box-b"] * 5)

    def test_list_and_status_show_configured_exclusions(self) -> None:
        samples = [fleet.BoxStatus(box.name) for box in (self.box, self.other)]
        with patch.object(cli, "status", return_value=self.peers), \
                patch.object(fleet, "collect", return_value=samples):
            for args in (("list",), ("status",)):
                code, output, _ = self.command(*args)
                self.assertEqual(code, 0)
                self.assertIn('exclude_repos=["demo"]', output)
            code, output, _ = self.command("status", "--json")
            self.assertEqual(code, 0)
            self.assertEqual({box["name"]: box.get("exclude_repos") for box in json.loads(output)["boxes"]},
                             {"box-a": ["demo"], "box-b": None})

    def test_low_trust_allowlist_and_input_rules_still_apply(self) -> None:
        box = config.parse_box({"name": "box-a", "trust": "low", "repos": ["allowed"],
                                "exclude_repos": ["demo"], "env_allow": ["CI"]})
        trust.admit(box, "allowed", ["CI=1"], False)
        for repo, env, untracked, reason in (("demo", [], False, REFUSAL),
                                            ("other", [], False, "not in its repos list"),
                                            ("allowed", ["OTHER=1"], False, "env_allow"),
                                            ("allowed", [], True, "--untracked is refused")):
            with self.subTest(repo=repo, reason=reason), self.assertRaisesRegex(ValueError, reason):
                trust.admit(box, repo, env, untracked)

    def test_invalid_exclusion_config(self) -> None:
        for settings in ('exclude_repos = "demo"', 'exclude_repos = ["demo", 7]',
                         'exclude_repos = [""]', 'exclude_repos = ["path/demo"]',
                         'exclude_repos = ["demo"]\nrepos = ["demo"]'):
            with self.subTest(settings=settings):
                config.config_path().write_text(f'[[box]]\nname = "box-a"\n{settings}\n')
                with self.assertRaisesRegex(ValueError, "exclude_repos"):
                    config.load()
