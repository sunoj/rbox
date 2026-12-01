# Optional HiBoss config, stamp rotation and private stdin transport regressions.
# Uses fixture boxes and the existing remote seam; never installs on a real machine.
import contextlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import config, ensure, hiboss, runner
from rbox.remote import Remote
import test_core


class HibossEnsureTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def configure(self) -> None:
        self.binary = self.root / "hiboss-linux"
        self.binary.write_bytes(b"synthetic Linux binary")
        self.key = self.root / ".config/rbox/hiboss/box-a.key"
        self.key.parent.mkdir(parents=True)
        self.key.write_text("synthetic-private-value\n")
        self.key.chmod(0o600)
        with config.config_path().open("a") as stream:
            stream.write('\n[hiboss]\nserver="https://hiboss.example.com"\nbinary="~/hiboss-linux"\n')
        self.box = config.load()[0]

    def test_settings_expand_binary_and_absent_key_still_ships_node(self) -> None:
        self.configure()
        self.assertEqual(self.box.hiboss.binary, self.binary)
        with_key = ensure.stamp(self.box)
        self.key.unlink()
        environment = hiboss.environment(self.box.hiboss, self.box.name)
        self.assertEqual(set(environment.files), {
            "hiboss", "hiboss-node.py", "hiboss_work.py", "hiboss_definition.py", "hiboss-install.sh"})
        without_key = ensure.stamp(self.box)
        self.assertNotEqual(without_key, with_key)
        self.assertNotEqual(without_key, ensure.stamp(replace(self.box, hiboss=None)))
        for name in environment.files:
            changed = hiboss.Environment({**environment.files, name: environment.files[name] + b"changed"})
            self.assertNotEqual(without_key, ensure.stamp(self.box, changed))
        self.key.write_text("synthetic-private-value\n")
        self.key.chmod(0o600)
        self.assertEqual(ensure.stamp(self.box), with_key)
        self.assertIsNone(hiboss.environment(None, self.box.name))

    def test_key_requires_exact_0600_and_one_line_without_leaking(self) -> None:
        self.configure()
        for mode in (0o400, 0o640, 0o604, 0o644, 0o602, 0o700):
            self.key.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(ValueError) as error:
                ensure.stamp(self.box)
            self.assertNotIn("synthetic-private-value", str(error.exception))
        self.key.chmod(0o600)
        for content in (b"", b"synthetic-private-value\nsecond\n", b"synthetic-private-value\xff"):
            self.key.write_bytes(content)
            with self.assertRaises(ValueError) as error:
                ensure.stamp(self.box)
            self.assertNotIn("synthetic-private-value", str(error.exception))

    def test_stamp_covers_script_binary_key_installer_and_server(self) -> None:
        self.configure()
        expected = ensure.stamp(self.box)
        environment = hiboss.environment(self.box.hiboss, self.box.name)
        for name in environment.files:
            data = environment.files[name] + b"changed"
            if name == "config.json":
                data = json.dumps({"server": "https://example.ts.net",
                                   "key": "rotated-synthetic-value"}).encode()
            changed = hiboss.Environment({**environment.files, name: data})
            self.assertNotEqual(expected, ensure.stamp(self.box, changed))
        self.key.write_text("rotated-synthetic-value\n")
        self.assertNotEqual(expected, ensure.stamp(self.box))
        self.key.write_text("synthetic-private-value\n")
        self.binary.write_bytes(b"upgraded synthetic binary")
        self.assertNotEqual(expected, ensure.stamp(self.box))
        self.assertNotIn("synthetic-private-value", repr(environment))
        self.assertNotIn(b"synthetic-private-value", environment.fingerprint())

    def test_ensure_sends_credentials_only_in_stdin_archive(self) -> None:
        self.configure()
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
                runner.Result(0), runner.Result(0, b"ensure complete\n")]) as execute:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(ensure.ensure(remote), 0)
        command = execute.call_args.args[0]
        self.assertNotIn("synthetic-private-value", command + output.getvalue())
        self.assertNotIn("bash -c", command)
        data = execute.call_args.kwargs["data"]
        size = int(data[:16], 16)
        self.assertIn(b"tar -xzf -", data[16:16 + size])
        self.assertTrue(execute.call_args.kwargs["admin"])
        with tarfile.open(fileobj=io.BytesIO(data[16 + size:]), mode="r:gz") as archive:
            self.assertEqual(set(archive.getnames()), {
                "hiboss", "hiboss-node.py", "hiboss_work.py", "hiboss_definition.py",
                "hiboss-install.sh", "config.json"})
            config_file = archive.extractfile("config.json")
            self.assertEqual(json.load(config_file), {
                "server": "https://hiboss.example.com", "key": "synthetic-private-value"})
            self.assertEqual(archive.getmember("config.json").mode, 0o600)

    def test_failed_install_does_not_stamp_or_expose_credentials(self) -> None:
        self.configure()
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
                runner.Result(0), runner.Result(1, b"install failed\n")]) as execute:
            with contextlib.redirect_stdout(io.StringIO()) as output, \
                    self.assertRaises(RuntimeError) as error:
                ensure.ensure(remote)
        self.assertNotIn("ensure_stamp", remote.state.data)
        self.assertNotIn("synthetic-private-value",
                         str(error.exception) + output.getvalue() + execute.call_args.args[0])

    def test_invalid_settings_are_rejected(self) -> None:
        for settings in (None, {}, {"server": 1, "binary": "binary"},
                         {"server": "ftp://example.com", "binary": "binary"},
                         {"server": "https://user:synthetic-private-value@example.com", "binary": "binary"}):
            with self.assertRaises(ValueError) as error:
                hiboss.parse(settings)
            self.assertNotIn("synthetic-private-value", str(error.exception))

    def installer_mocks(self) -> str:
        return '''
uname() { echo x86_64; }
python3() { return 0; }
stat() { printf '%s\\n' "$CONFIG_OWNER"; }
install() {
    printf 'install %s\\n' "$*"
    if [ "$1" = -d ]; then
        mkdir -p "${@: -1}"
        chmod "$3" "${@: -1}"
    fi
}
chown() { printf 'chown %s\\n' "$*"; }
user=builder
HIBOSS_PAYLOAD="$HOME/payload"
'''

    def test_installer_prepares_config_parent_without_recursive_ownership_changes(self) -> None:
        source = (ensure.BOOTSTRAP / "hiboss-install.sh").read_text()
        parts = source.split('config="$HOME/.config/hiboss/config.json"', 1)
        self.assertEqual(len(parts), 2)
        for owner in ("missing", "0", "1000"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                parent = home / ".config"
                if owner != "missing":
                    parent.mkdir(mode=0o755)
                    parent.chmod(0o755)
                result = subprocess.run(
                    ["bash", "-s"], input="umask 077\n" + self.installer_mocks() + parts[0],
                    capture_output=True, text=True,
                    env={"HOME": directory, "PATH": os.defpath, "CONFIG_OWNER": owner}, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                shipped = (("hiboss", "0755"), ("hiboss-node.py", "0755"),
                           ("hiboss_work.py", "0644"), ("hiboss_definition.py", "0644"))
                self.assertEqual(result.stdout.splitlines()[:4], [
                    f"install -m {mode} {home}/payload/{name} /usr/local/bin/{name}"
                    for name, mode in shipped])
                operations = result.stdout.splitlines()[4:]
                nested = f"install -d -m 0700 -o builder {parent}/hiboss"
                expected = [nested]
                if owner == "missing":
                    expected.insert(0, f"install -d -m 0700 -o builder {parent}")
                elif owner == "0":
                    expected.insert(0, f"chown builder {parent}")
                self.assertEqual(operations, expected)
                self.assertTrue((parent / "hiboss").is_dir())
                self.assertEqual((parent / "hiboss").stat().st_mode & 0o777, 0o700)
                if owner != "missing":
                    self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
                else:
                    self.assertEqual(parent.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
