# Bootstrap stamp and failure regression tests with no remote side effects.
# Uses unittest mocks and the fixture-backed CoreTests environment.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, ensure, jobs, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.stamps.policy import identity
import test_core


class EnsureTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_stamp_covers_environment_inputs(self) -> None:
        expected = ensure.stamp(self.box)
        for changed in (replace(self.box, tools={"rust": "1.90.0"}),
                        replace(self.box, user="build"),
                        replace(self.box, packages=("lld",))):
            self.assertNotEqual(expected, ensure.stamp(changed))
        self.assertEqual(expected, ensure.stamp(replace(self.box, jobs=8)))
        self.assertEqual(expected, ensure.stamp(replace(self.box, admin="admin")))
        with patch.object(ensure, "__version__", "different"):
            self.assertEqual(expected, ensure.stamp(self.box))

    def test_matching_stamp_is_noop(self) -> None:
        expected = ensure.stamp(self.box)
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, expected.encode())) as execute, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertIn("no-op", output.getvalue())
        self.assertEqual(execute.call_count, 1)
        self.assertTrue(execute.call_args.kwargs["admin"])
        self.assertIn("getent passwd builder", execute.call_args.args[0])
        self.assertEqual(State(self.box.name).data["ensure_stamp"], expected)

    def test_stamp_without_foundry_includes_login_profile_installer(self) -> None:
        box = replace(self.box, tools={})
        original = (ensure.BOOTSTRAP / "base.sh").read_bytes()
        payload = ensure.script(box)
        self.assertIn(original, payload)
        self.assertIn((ensure.BOOTSTRAP / "profile-path.py").read_bytes(), payload)
        from rbox.stamps import digest
        expected = ensure.stamp(box)
        self.assertEqual(expected, digest(ensure.components(box)))
        with patch.object(ensure.Path, "read_bytes", return_value=original):
            self.assertNotEqual(expected, digest(ensure.components(box)))
        self.assertNotIn(b"foundryup", ensure.bootstrap(box, ensure.stamp(box), False))

    def test_foundry_version_and_script_change_stamp_only_when_enabled(self) -> None:
        box = replace(self.box, tools={"rust": "stable", "foundry": "stable"})
        expected = ensure.stamp(box)
        self.assertNotEqual(expected, ensure.stamp(self.box))
        changed = replace(box, tools={"rust": "stable", "foundry": "v1.3.5"})
        self.assertNotEqual(expected, ensure.stamp(changed))
        with patch.object(ensure, "script", return_value=b"same script"):
            self.assertNotEqual(ensure.stamp(box), ensure.stamp(self.box))
            self.assertNotEqual(ensure.stamp(box), ensure.stamp(changed))
        scripts = self.root / "bootstrap"
        scripts.mkdir()
        (scripts / "tools").mkdir()
        for name in ("base.sh", "tools/rust.sh", "tools/foundry.sh", "profile-path.py"):
            (scripts / name).write_bytes((ensure.BOOTSTRAP / name).read_bytes())
        without_foundry = ensure.stamp(self.box)
        with patch.object(ensure, "BOOTSTRAP", scripts):
            with (scripts / "tools/foundry.sh").open("ab") as stream:
                stream.write(b"\n# installer changed\n")
            self.assertNotEqual(expected, ensure.stamp(box))
            self.assertEqual(without_foundry, ensure.stamp(self.box))

    def test_foundry_bootstrap_passes_versions_and_probes_as_build_user(self) -> None:
        for version in ("stable", "v1.3.5"):
            box = replace(self.box, user="build", packages=("lld", "rsync"),
                          tools={"rust": "1.90.0", "foundry": version})
            payload = ensure.bootstrap(box, ensure.stamp(box), False).decode()
            with self.subTest(version=version):
                self.assertIn("set -- build lld rsync\n", payload)
                self.assertIn("set -- build 1.90.0\n", payload)
                self.assertIn(f"set -- build {version}\n", payload)
                self.assertIn('bash -s -- "$foundry"', payload)
                self.assertIn('runuser -u "$user" -- env -i ', payload)
                self.assertIn('export FOUNDRY_DIR="$HOME/.foundry"', payload)
                self.assertIn('if [ ! -x "$FOUNDRY_DIR/bin/foundryup" ]; then', payload)
                self.assertIn("curl --proto '=https' --tlsv1.2 --fail --location "
                              "--connect-timeout 20 --max-time 180", payload)
                self.assertIn('"$FOUNDRY_DIR/bin/foundryup" --install "$1"', payload)
                for tool in ("forge", "cast", "anvil"):
                    probe = f'"$FOUNDRY_DIR/bin/{tool}" --version'
                    self.assertIn(probe, payload)
                    self.assertLess(payload.index(probe), payload.index('> "$HOME/.rbox/stamp.tmp"'))

    def test_matching_foundry_stamp_skips_second_bootstrap(self) -> None:
        remote = Remote(replace(self.box, tools={"rust": "stable", "foundry": "v1.3.5"}))
        expected = ensure.stamp(remote.box)
        with patch.object(remote, "execute", side_effect=[runner.Result(0),
                          runner.Result(0, b"ensure complete\n"),
                          runner.Result(0, expected.encode())]) as execute:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ensure.ensure(remote), 0)
                self.assertEqual(ensure.ensure(remote), 0)
        self.assertEqual(execute.call_count, 3)
        self.assertEqual(sum(call.kwargs["data"] is not None for call in execute.call_args_list), 1)

    def test_reset_forces_bootstrap_despite_matching_remote_stamp(self) -> None:
        remote = Remote(self.box)
        remote.state.data["reset_pending"] = True
        remote.state.save()
        with patch.object(remote, "execute", side_effect=[
            runner.Result(0, ensure.stamp(self.box).encode()), runner.Result(0, b"ensure complete\n")
        ]) as execute, contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote)
        payload = execute.call_args.kwargs["data"].decode()
        self.assertIn("flock -w 3600 9", payload)
        self.assertNotIn("Box is busy", payload)
        self.assertTrue(execute.call_args.kwargs["admin"])
        self.assertIn("useradd -m -s /bin/bash builder", payload)
        self.assertIn('runuser -u "$user" -- env -i', payload)
        self.assertNotIn("sudo", payload)
        self.assertIn('"$CARGO_HOME/bin/rustup" run "$rust" rustc --version', payload)
        self.assertIn("[ 1 = 0 ]", payload)
        self.assertFalse(remote.state.data["reset_pending"])

    def test_failed_bootstrap_does_not_write_local_stamp(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[runner.Result(0),
                          runner.Result(1, stderr=b"install failed")]), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "install failed"):
                ensure.ensure(remote)
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_run_precondition_repairs_reset_or_mismatch(self) -> None:
        remote = Remote(self.box)
        expected = ensure.stamp(self.box)
        remote.state.ensured("wrong")
        with patch.object(remote, "execute", side_effect=[runner.Result(0, b"wrong"),
                          runner.Result(0, json.dumps({**identity(self.box), "stamp": "wrong"}).encode()),
                          runner.Result(0),
                          runner.Result(0, expected.encode())]), patch.object(remote, "heal") as heal:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ensure.require(remote), expected)
        heal.assert_called_once()
        remote.state.data["reset_pending"] = True
        remote.state.save()
        with patch.object(remote, "execute", side_effect=[runner.Result(0, expected.encode()),
                          runner.Result(3), runner.Result(0, expected.encode())]), \
                patch.object(remote, "heal") as heal:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ensure.require(remote), expected)
        heal.assert_called_once()

    def test_missing_completion_reports_exit_tail_and_apt_hint(self) -> None:
        for result in (runner.Result(0, b"apt-get update\n"),
                       runner.Result(17, b"ensure complete\n", b"apt install failed\n"),
                       runner.Result(0, b"not ensure complete\n")):
            remote = Remote(self.box)
            with self.subTest(result=result), patch.object(remote, "execute", side_effect=[
                runner.Result(0), result
            ]), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, f"exit code {result.code}") as error:
                    ensure.ensure(remote)
                if b"apt" in result.stdout + result.stderr:
                    self.assertIn("DPkg::Lock::Timeout", str(error.exception))
            self.assertNotIn("ensure_stamp", remote.state.data)

    def test_failure_tail_is_bounded(self) -> None:
        output = b"old output\n" + b"recent output\n" * 20
        with self.assertRaises(RuntimeError) as error:
            ensure.check_completion(runner.Result(1, output))
        self.assertNotIn("old output", str(error.exception))
        self.assertEqual(str(error.exception).count("recent output"), 20)

    def test_failed_stamp_probe_reports_exit_and_does_not_bootstrap(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(
                255, stderr=b"transport failed")) as execute:
            with self.assertRaisesRegex(RuntimeError, "exit code 255"):
                ensure.ensure(remote)
        self.assertEqual(execute.call_count, 1)
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_bootstrap_timeout_preserves_output_and_does_not_mark_ensured(self) -> None:
        remote = Remote(self.box)
        timeout = runner.CommandTimeout("ssh", 1, runner.Result(-9, b"apt-get update\n"))
        with patch.object(remote, "execute", side_effect=[runner.Result(0), timeout]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "exit code -9") as error:
                ensure.ensure(remote)
        self.assertIn("apt-get update", str(error.exception))
        self.assertIn("DPkg::Lock::Timeout", str(error.exception))
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_bootstrap_disables_apt_srv_lookups_before_first_apt_call(self) -> None:
        # Fake-IP DNS proxies resolve apt's SRV lookups to proxy addresses (HTTP 500 / TLS EOF).
        payload = ensure.bootstrap(self.box, "stamp", False).decode()
        setting = payload.index('Acquire::EnableSrvRecords "false"')
        self.assertIn("/etc/apt/apt.conf.d/99rbox-no-srv-records", payload)
        self.assertIn("chmod 0644 /etc/apt/apt.conf.d/99rbox-no-srv-records", payload)
        self.assertLess(setting, payload.index("apt-get -o"))

    def test_bootstrap_waits_for_lock_with_flock_w(self) -> None:
        payload = ensure.bootstrap(self.box, "stamp", False).decode()
        self.assertIn(jobs.lock_script(jobs.LOCK_TIMEOUT), payload)
        self.assertIn("flock -w 3600 9", payload)
        self.assertLess(payload.index("flock -w 3600 9"), payload.index("flock -n 9"))
        self.assertNotIn("flock -s", payload)
        self.assertNotIn("Box is busy", payload)
        custom = ensure.bootstrap(self.box, "stamp", False, lock_timeout=90).decode()
        self.assertIn(jobs.lock_script(90), custom)
        self.assertIn("flock -w 90 9", custom)

    def test_ensure_includes_lock_wait_in_transport_deadline(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
            runner.Result(0), runner.Result(0, b"ensure complete\n")
        ]) as execute, contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote, lock_timeout=90)
        self.assertEqual(execute.call_args.kwargs["timeout"], ensure.ENSURE_TIMEOUT + 90)
        self.assertIn("flock -w 90 9", execute.call_args.kwargs["data"].decode())

    def test_lock_timeout_raises_and_maps_to_exit_75(self) -> None:
        remote = Remote(self.box)
        message = "Box lock not acquired within 1 s"
        with patch.object(remote, "execute", side_effect=[
            runner.Result(0), runner.Result(75, f"{message}\n".encode())
        ]), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(jobs.LockTimeout) as error:
                ensure.ensure(remote, lock_timeout=1)
        self.assertEqual(str(error.exception), message)
        self.assertNotIn("ensure_stamp", remote.state.data)
        with patch.object(Remote, "execute", side_effect=[
            runner.Result(0), runner.Result(75, stderr=f"{message}\n".encode())
        ]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(cli.main(["ensure", "box-a", "--lock-timeout", "1"]), 75)
        self.assertIn(message, output.getvalue())

    def test_busy_box_is_no_longer_a_special_ensure_path(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
            runner.Result(0), runner.Result(1, b"Box is busy\n")
        ]), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "exit code 1"):
                ensure.ensure(remote)
        self.assertNotIn("ensure_stamp", remote.state.data)
        self.assertNotIn("Box is busy", ensure.bootstrap(self.box, "stamp", False).decode())

    def test_invalid_lock_timeout_never_contacts_remote(self) -> None:
        with patch.object(Remote, "execute") as execute, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["ensure", "box-a", "--lock-timeout", "-1"]), 1)
        execute.assert_not_called()
