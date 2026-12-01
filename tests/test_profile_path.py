# Managed login-profile regressions and shared job/bootstrap PATH coverage.
# Uses fake homes, the runner seam, and hermetic shell startup without host profiles.
import contextlib
import io
import runpy
import shlex
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import ensure, jobs, runner, toolchain
from rbox.remote import Remote
import test_core

BEGIN = b"# >>> rbox toolchain PATH >>>"
END = b"# <<< rbox toolchain PATH <<<"


class ProfilePathTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def install(self, path: str = toolchain.TOOLCHAIN) -> runner.Result:
        return runner.run([sys.executable, "-", path],
                          data=(ensure.BOOTSTRAP / "profile-path.py").read_bytes(),
                          env={"HOME": str(self.root)})

    def test_inserts_once_and_rerun_is_identical(self) -> None:
        self.install().check()
        profile = self.root / ".profile"
        first = profile.read_bytes()
        self.install().check()
        self.assertEqual(profile.read_bytes(), first)
        self.assertEqual(first.count(BEGIN), 1)
        self.assertEqual(first.count(END), 1)
        self.assertIn(f'export PATH="{toolchain.TOOLCHAIN}:$PATH"'.encode(), first)
        self.assertEqual(profile.stat().st_mode & 0o777, 0o644)
        self.assertFalse((self.root / ".bash_profile").exists())
        self.assertFalse((self.root / ".bash_login").exists())

    def test_replaces_duplicate_blocks_preserving_other_bytes_and_mode(self) -> None:
        profile = self.root / ".profile"
        old = BEGIN + b'\nexport PATH="old"\n' + END + b"\n"
        before = b"# custom \xff\r\nexport EDITOR=vi\r\n"
        between = b"# another custom section\n"
        after = b"export PATH=/custom/bin:$PATH\n"
        profile.write_bytes(before + old + between + old + after)
        profile.chmod(0o640)
        self.install().check()
        result = profile.read_bytes()
        self.assertEqual(result.split(BEGIN)[0], before + between + after)
        self.assertEqual(result.count(BEGIN), 1)
        self.assertEqual(result.count(END), 1)
        self.assertNotIn(b'PATH="old"', result)
        self.assertEqual(profile.stat().st_mode & 0o777, 0o640)
        self.install().check()
        self.assertEqual(profile.read_bytes(), result)
        shell = 'export PATH=/usr/bin:/bin; . "$HOME/.profile"; printf "%s\\n" "$PATH"'
        evaluated = runner.run(["/usr/bin/env", "-i", f"HOME={self.root}",
                                "/bin/bash", "--noprofile", "-lc", shell]).check()
        expected = toolchain.TOOLCHAIN.replace("$HOME", str(self.root))
        self.assertEqual(evaluated.stdout.decode(), expected + ":/custom/bin:/usr/bin:/bin\n")

    def test_atomic_update_keeps_symlink_target_mode_and_other_content(self) -> None:
        directory = self.root / "profiles"
        directory.mkdir()
        target = directory / "login"
        target.write_bytes(b"export EDITOR=vi\n")
        target.chmod(0o640)
        inode = target.stat().st_ino
        profile = self.root / ".profile"
        profile.symlink_to("profiles/login")
        self.install().check()
        self.assertTrue(profile.is_symlink())
        self.assertEqual(str(profile.readlink()), "profiles/login")
        self.assertTrue(target.read_bytes().startswith(b"export EDITOR=vi\n"))
        self.assertEqual(target.read_bytes().count(BEGIN), 1)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertNotEqual(target.stat().st_ino, inode)
        self.assertEqual(list(directory.iterdir()), [target])

    def test_failed_atomic_replace_leaves_original_and_removes_temporary_file(self) -> None:
        profile = self.root / ".profile"
        original = b"export EDITOR=vi\n"
        profile.write_bytes(original)
        installer = runpy.run_path(str(ensure.BOOTSTRAP / "profile-path.py"))
        with patch("os.replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                installer["install"](self.root, toolchain.TOOLCHAIN)
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(list(self.root.glob("..profile.rbox-*")), [])

    def test_rerun_replaces_path_without_duplication(self) -> None:
        self.install().check()
        changed = "$HOME/other/bin"
        self.install(changed).check()
        result = (self.root / ".profile").read_bytes()
        self.assertEqual(result.count(BEGIN), 1)
        self.assertIn(f'export PATH="{changed}:$PATH"'.encode(), result)
        self.assertNotIn(toolchain.TOOLCHAIN.encode(), result)

    def test_existing_bash_profiles_are_updated_without_sourcing_them(self) -> None:
        for name in (".bash_profile", ".bash_login"):
            (self.root / name).write_bytes(b"touch \"$HOME/should-not-exist\"\n")
        self.install().check()
        for name in (".profile", ".bash_profile", ".bash_login"):
            result = (self.root / name).read_bytes()
            self.assertEqual(result.count(BEGIN), 1)
            if name != ".profile":
                self.assertTrue(result.startswith(b'touch "$HOME/should-not-exist"\n'))
        self.assertFalse((self.root / "should-not-exist").exists())

    def test_missing_final_newline_is_preserved_with_separator(self) -> None:
        profile = self.root / ".profile"
        original = b"# user's last line"
        profile.write_bytes(original)
        self.install().check()
        result = profile.read_bytes()
        self.assertTrue(result.startswith(original + b"\n" + BEGIN))
        self.install().check()
        self.assertEqual(profile.read_bytes(), result)

    def test_malformed_markers_fail_without_writing_any_profile(self) -> None:
        profile = self.root / ".profile"
        profile.write_bytes(b"# keep\n")
        bash_profile = self.root / ".bash_profile"
        for malformed in (BEGIN + b"\n", END + b"\n", BEGIN + b"\n" + BEGIN + b"\n"):
            with self.subTest(malformed=malformed):
                bash_profile.write_bytes(malformed)
                self.assertNotEqual(self.install().code, 0)
                self.assertEqual(profile.read_bytes(), b"# keep\n")
                self.assertEqual(bash_profile.read_bytes(), malformed)

    def test_job_and_bootstrap_use_shared_path_and_stamp_tracks_changes(self) -> None:
        original_stamp = ensure.stamp(self.box)
        changed = "$HOME/new/bin"
        remote = Remote(self.box)
        job = "a" * 32
        with patch.object(toolchain, "TOOLCHAIN", changed), patch.object(
            Remote, "prepare", return_value=["ssh", "builder@box-a"]
        ), patch.object(runner, "run", return_value=runner.Result(0, job.encode())) as run, patch.object(
            jobs, "require", return_value="stamp"
        ), patch.object(jobs.uuid, "uuid4") as identifier:
            identifier.return_value.hex = job
            self.assertEqual(jobs.start(remote, ["true"]), job)
            launch = run.call_args.kwargs["data"].decode()
            expected = changed + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            self.assertIn(f'PATH="{expected}"', launch)
            self.assertIn(shlex.quote(changed).encode(), ensure.script(self.box))
            self.assertNotEqual(original_stamp, ensure.stamp(self.box))

    def test_ensure_ships_installer_after_toolchains_as_build_user(self) -> None:
        remote = Remote(replace(self.box, tools={"rust": "stable", "foundry": "stable"}))
        with patch.object(Remote, "prepare", return_value=["ssh", "root@box-a"]), patch.object(
            runner, "run", side_effect=[runner.Result(0), runner.Result(0, b"ensure complete\n")]
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ensure.ensure(remote), 0)
        payload = run.call_args.kwargs["data"].decode()
        command = f'runuser -u builder -- env -i HOME="$HOME" USER=builder LOGNAME=builder /usr/bin/python3'
        self.assertIn(command, payload)
        self.assertIn((ensure.BOOTSTRAP / "profile-path.py").read_text(), payload)
        self.assertLess(payload.index('"$FOUNDRY_DIR/bin/anvil" --version'), payload.index(command))
        self.assertLess(payload.index(command), payload.index('> "$HOME/.rbox/stamp.tmp"'))

    def test_profile_installer_changes_environment_stamp(self) -> None:
        original = ensure.stamp(self.box)
        scripts = self.root / "bootstrap"
        scripts.mkdir()
        (scripts / "tools").mkdir()
        for name in ("base.sh", "tools/rust.sh", "profile-path.py"):
            (scripts / name).write_bytes((ensure.BOOTSTRAP / name).read_bytes())
        with (scripts / "profile-path.py").open("ab") as stream:
            stream.write(b"\n# updated installer\n")
        with patch.object(ensure, "BOOTSTRAP", scripts):
            self.assertNotEqual(original, ensure.stamp(self.box))

    def test_login_shell_restores_toolchain_after_fake_system_profile_reset(self) -> None:
        cargo = self.root / ".cargo/bin"
        cargo.mkdir(parents=True)
        (cargo / "rustc").write_text("#!/bin/sh\nexit 0\n")
        (cargo / "rustc").chmod(0o755)
        # Skip real host profiles; simulate /etc/profile and Bash's profile selection.
        script = '''shopt -q login_shell || exit 1
export PATH=/usr/bin:/bin
if [ -r "$HOME/.bash_profile" ]; then . "$HOME/.bash_profile"
elif [ -r "$HOME/.bash_login" ]; then . "$HOME/.bash_login"
else . "$HOME/.profile"; fi
printf '%s\\n' "$PATH"
command -v rustc
'''
        for name in (".profile", ".bash_login", ".bash_profile"):
            with self.subTest(profile=name):
                (self.root / name).write_text("export PATH=/custom/bin:$PATH\n")
                self.install().check()
                result = runner.run(["/usr/bin/env", "-i", f"HOME={self.root}",
                                     "/bin/bash", "--noprofile", "-lc", script]).check()
                self.assertEqual(result.stdout.decode().splitlines(), [
                    toolchain.TOOLCHAIN.replace("$HOME", str(self.root)) + ":/custom/bin:/usr/bin:/bin",
                    str(cargo / "rustc")])
