# Colab configuration, discovery and multiplexed transport with fake executables.
# Covers concurrency, retry bounds and privilege separation without real runtimes.
import os
import shlex
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from rbox import config, discovery, ensure, pick, reachability, runner
from rbox.colab import session, settings, transport
from rbox.remote import Remote
import colab_fakes
import test_core


class ColabTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        binaries = colab_fakes.install(self.root)
        env = patch.dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}",
                         COLAB_FAKE_ROOT=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.box = config.load()[0]

    def test_config_accepts_names_trust_and_full_hooks(self) -> None:
        raw = dict(name="box-e", via="colab", machine="rbox-box-e")
        for name in ("a", "0", "a" * 40, "abc-1"):
            self.assertTrue(config.parse_box(raw | {"machine": name}).non_tailnet)
        self.assertEqual(self.box.trust, "full")
        self.assertEqual(config.parse_box(raw | {"trust": "low", "repos": ["demo"]}).trust, "low")
        config.parse_box(raw | {"after_ensure": ["true"]})
        for extra in ({"machine": ""}, {"machine": "A"}, {"machine": "-x"},
                      {"machine": "x_y"}, {"machine": "a" * 41}, {"machine": "x y"},
                      {"user": "root"}, {"wake": {}}, {"trust": "other"},
                      {"trust": "low", "repos": ["demo"], "after_ensure": ["true"]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                config.parse_box(raw | extra)

    def test_missing_cli_and_executable_check(self) -> None:
        cli = settings.load()
        self.assertEqual(discovery.provider_cli([self.box]), "colab")
        cli.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "not executable"):
            discovery.provider_cli([self.box])
        config.config_path().write_text('[[box]]\nname="box-e"\nvia="colab"\nmachine="a"\n')
        with self.assertRaisesRegex(ValueError, "colab.cli"):
            config.load()

    def test_discovery_absent_present_and_safe_failure(self) -> None:
        peer, _ = discovery.resolve(self.box, [], lambda *_: self.fail("tailscale"))
        self.assertTrue(peer.online)
        self.assertEqual((peer.identity, peer.path), (("", ""), "absent"))
        self.assertFalse(any("new" in row for row in colab_fakes.calls(self.root, "colab cli")))
        home = session.directory(self.box.name)
        (home / "sessions.json").write_text('{"rbox-box-e":{"endpoint":"runtime-one"}}')
        self.assertEqual(session.peer(self.box).identity, ("runtime-one", ""))
        (self.root / "cli-fail").touch()
        with self.assertRaisesRegex(RuntimeError, "^Colab CLI sessions failed \\(exit code 1\\); details in ") \
                as caught:
            session.peer(self.box)
        self.assertNotIn("private-response", str(caught.exception))
        self.assertEqual((home / "cli.err").read_text(), "private-response\n")
        self.assertEqual((home / "cli.err").stat().st_mode & 0o777, 0o600)

    def test_concurrent_master_and_session_created_once(self) -> None:
        expected = ensure.stamp(self.box, None).encode()
        sample = reachability.Sample(runner.Result(0, expected), time.time(), True)
        with patch.object(reachability, "probe", return_value=sample):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(lambda _: ensure.ensure(Remote(self.box)), range(2))), [0, 0])
        self.assertEqual(sum("new" in row for row in colab_fakes.calls(self.root, "colab cli")), 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: transport.ssh_argv(self.box), range(2)))
        self.assertEqual(results[0], results[1])
        calls = colab_fakes.calls(self.root, "ssh")
        self.assertEqual(sum("-fN" in row for row in calls), 1)
        self.assertEqual(sum("new" in row for row in colab_fakes.calls(self.root, "colab cli")), 1)
        master = next(row for row in calls if "-fN" in row)
        proxy = next(item.split("=", 1)[1] for item in master if item.startswith("ProxyCommand="))
        self.assertEqual(shlex.split(proxy)[0], str(settings.load()))
        self.assertIn("--proxy-mode", shlex.split(proxy))
        path = next(item.split("=", 1)[1] for item in master if item.startswith("ControlPath="))
        self.assertLess(len(os.fsencode(path)), 100)
        self.assertIn("HostKeyAlias=colab-runtime-one", master)
        for option in ("IdentityAgent=none", "IdentitiesOnly=yes", "ForwardAgent=no",
                       "ClearAllForwardings=yes", "StrictHostKeyChecking=accept-new"):
            self.assertIn(option, master)
        self.assertIn("ControlMaster=no", results[0])
        self.assertIn("ProxyCommand=false", results[0])
        self.assertEqual(session.directory(self.box.name).stat().st_mode & 0o777, 0o700)

    def test_execute_and_transfer_recover_dead_master_on_next_call(self) -> None:
        colab_fakes.runtime(self.box)
        remote = Remote(self.box, quiet=True)
        for transfer in (False, True):
            (self.root / "die").touch()
            before = len([r for r in colab_fakes.calls(self.root, "ssh") if "-fN" in r])
            operation = remote.transfer if transfer else remote.execute
            self.assertEqual(operation("cat", data=b"binary\0payload").code, 255)
            self.assertEqual(operation("cat", data=b"binary\0payload").stdout, b"binary\0payload")
            after = len([r for r in colab_fakes.calls(self.root, "ssh") if "-fN" in r])
            self.assertEqual(after - before, 2 if not transfer else 1)

    def test_remote_exit255_with_live_master_is_not_retried(self) -> None:
        colab_fakes.runtime(self.box)
        remote = Remote(self.box, quiet=True)
        (self.root / "exit255").touch()
        self.assertEqual(remote.execute("exit 255").code, 255)
        commands = [r for r in colab_fakes.calls(self.root, "ssh") if r[-1].endswith("255'")]
        self.assertEqual(len(commands), 1)
        self.assertTrue(any("exit" in row and "-O" in row for row in colab_fakes.calls(self.root, "ssh")))
        self.assertFalse((self.root / "master").exists())
        (self.root / "exit255").unlink()
        self.assertEqual(remote.execute("true").code, 0)
        self.assertEqual(sum("-fN" in row for row in colab_fakes.calls(self.root, "ssh")), 2)

    def test_build_wrapper_admin_and_interactive_shell(self) -> None:
        colab_fakes.runtime(self.box)
        line = transport.command("echo 'hello'", "builder", "box-e")
        self.assertIn("id -u builder", line)
        self.assertIn("sudo -n -u builder -H bash -c", line)
        self.assertIn('cd -- "$HOME"', line)
        self.assertIn("run rbox ensure box-e", line)
        self.assertEqual(transport.command("id", "builder", "box-e", admin=True), "id")
        remote = Remote(self.box, quiet=True)
        argv, _ = remote.prepare_request("", 120, True, False)
        self.assertIn("-t", argv)
        self.assertIn("exec bash -l", argv[-1])
        self.assertIn(b"useradd -m -s /bin/bash -d /home/builder builder",
                      ensure.bootstrap(self.box, "fixture", False))

    def test_pick_never_discovers_colab(self) -> None:
        with patch.object(discovery, "resolve", side_effect=AssertionError("discovered")):
            self.assertEqual(pick.rank([self.box], []), [])
        with patch.object(pick, "status", side_effect=AssertionError("tailscale")):
            self.assertEqual(pick.pick(), 1)

    def test_new_endpoint_resets_existing_stamp(self) -> None:
        colab_fakes.runtime(self.box)
        remote = Remote(self.box)
        remote.state.data.update(identity=["old-runtime", ""], ensure_stamp="old")
        remote.state.save()
        with patch.object(remote, "heal", side_effect=RuntimeError("auto ensure reached")):
            with self.assertRaisesRegex(RuntimeError, "auto ensure reached"):
                remote.prepare(time.monotonic() + 120)
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_dead_master_does_not_trigger_immediate_reconnection(self) -> None:
        colab_fakes.runtime(self.box)
        (self.root / "die-always").touch()
        self.assertEqual(Remote(self.box, quiet=True).execute("true").code, 255)
        masters = [r for r in colab_fakes.calls(self.root, "ssh") if "-fN" in r]
        self.assertEqual(len(masters), 1)

    def test_observation_does_not_allocate_missing_runtime(self) -> None:
        remote = Remote(self.box, quiet=True, observation=True)
        with self.assertRaisesRegex(RuntimeError, "no Colab runtime; run rbox ensure box-e"):
            remote.execute("true")
        self.assertFalse(any("new" in row for row in colab_fakes.calls(self.root, "colab cli")))

    def test_identity_change_between_discovery_and_transport_is_rejected(self) -> None:
        colab_fakes.runtime(self.box)
        transport.ssh_argv(self.box)
        home = session.directory(self.box.name)
        (home / "sessions.json").write_text('{}')
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            transport.ssh_argv(self.box, expected="runtime-one")
        self.assertEqual(sum("new" in row for row in colab_fakes.calls(self.root, "colab cli")), 0)

    def test_socket_directory_rejects_foreign_owner_permissions_and_symlink(self) -> None:
        for uid, mode in ((os.getuid() + 1, 0o40700), (os.getuid(), 0o40755),
                          (os.getuid(), 0o120700)):
            info = SimpleNamespace(st_uid=uid, st_mode=mode)
            with patch.object(Path, "lstat", return_value=info), self.assertRaises(ValueError):
                transport.control_path(self.root, "runtime-one")
