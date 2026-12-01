# CLI remote-path regressions using fixture configuration and the runner seam.
# Covers sync, exec, run and fetch without contacting a box or running commands.
import contextlib
import io
import re
import shlex
import tarfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch

import test_core
from rbox import cli, jobs, runner
from rbox.remote import Remote

JOB = "a" * 32
HEAD = "b" * 40


class LocalHomePathTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def invoke(self, action: str, path: str) -> tuple[str, list[str]]:
        self.scripts: list[str] = []
        arguments = [action, "box-a"]
        if action == "run":
            arguments += ["--dir", path, "--repo", "demo"]
        elif action == "fetch":
            arguments += [path, str(self.root / "fetched")]
        else:
            arguments += [str(self.root), "--to", path]
        if action in ("run", "exec"):
            arguments += ["--", "printf", "%s", str(self.root / "command-argument")]

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(runner, "run", side_effect=self.runner_run))
            stack.enter_context(patch.object(runner, "pipeline", side_effect=self.pipeline))
            stack.enter_context(patch.object(Remote, "prepare", return_value=[
                "ssh", "builder@box-a.example.ts.net"]))
            stack.enter_context(patch.object(jobs, "require", return_value="stamp"))
            stack.enter_context(patch("rbox.transfer.require", return_value="stamp"))
            identifier = stack.enter_context(patch.object(jobs.uuid, "uuid4"))
            identifier.return_value.hex = JOB
            stack.enter_context(patch.object(jobs, "follow", return_value=0))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            error = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(cli.main(arguments), 0)
        return error.getvalue(), self.scripts

    def runner_run(self, argv: list[str], **options: object) -> runner.Result:
        if argv[0] == "git":
            self.assertEqual(Path(str(options["cwd"])).resolve(), self.root.resolve())
            answers = {"--show-toplevel": str(self.root), "HEAD": HEAD,
                       "--git-common-dir": str(self.root / "demo/.git")}
            return runner.Result(0, answers.get(argv[-1], "").encode())
        script = argv[-1]
        if script.startswith("git -C"):
            self.scripts.append(script)
            return runner.Result(0, HEAD.encode())
        self.assertEqual(script, "bash -s")
        script = cast(bytes, options["data"]).decode()
        self.scripts.append(script)
        worker = re.search(r"cat > [^\n]+/worker\.sh <<'(RBOX_[0-9a-f]{32})'\n(.*?)\n\1\n",
                           script, re.S)
        if worker is None:
            self.fail("Job launch must write its generated worker script")
        self.scripts.append(worker.group(2))
        return runner.Result(0, JOB.encode())

    def pipeline(self, commands: list[list[str]], *, output: Path | None = None,
                 data: bytes | None = None,
                 **_: object) -> runner.Result:
        if commands[-1][0] == "ssh":
            self.assertIsInstance(data, bytes)
            frame = cast(bytes, data)
            if commands[-1][-1] == "bash -s":
                self.scripts.append(frame.decode())
            else:
                self.assertEqual(shlex.split(commands[-1][-1])[:2], ["python3", "-c"])
                size = int(frame[:16], 16)
                self.assertEqual(len(frame), 16 + size)
                self.scripts.append(frame[16:16 + size].decode())
            if output is not None:
                with tarfile.open(output, "w:gz") as archive:
                    member = tarfile.TarInfo("tree")
                    member.type = tarfile.DIRTYPE
                    archive.addfile(member)
        elif output is not None:
            output.write_bytes(b"")
        return runner.Result(0)

    def assert_rewritten(self, action: str) -> None:
        home = str(Path.home())
        for suffix in ("", "/", "/.rbox/work/space tree"):
            with self.subTest(suffix=suffix):
                original = home + suffix
                rewritten = "~" + suffix
                error, scripts = self.invoke(action, original)
                rewrites = [line for line in error.splitlines() if "rewrote local home path" in line]
                self.assertEqual(rewrites, [
                    f"rbox: rewrote local home path {original} to {rewritten}; quote ~ to silence this"])
                path = jobs.remote_path(rewritten)
                verb = "mkdir -p -- " if action == "sync" else "cd -- "
                self.assertIn(verb + path, "\n".join(scripts))
                if action == "exec":
                    self.assertIn("mkdir -p -- " + path, "\n".join(scripts))
                if action in ("exec", "run"):
                    self.assertIn("cd -- " + path, scripts[-1])
                    self.assertIn(shlex.join(["printf", "%s", str(self.root / "command-argument")]),
                                  "\n".join(scripts))

    def test_sync_rewrites_shell_expanded_local_home_before_transfer(self) -> None:
        self.assert_rewritten("sync")

    def test_exec_rewrites_shell_expanded_local_home_before_transfer_and_launch(self) -> None:
        self.assert_rewritten("exec")

    def test_run_rewrites_shell_expanded_local_home_before_launch(self) -> None:
        self.assert_rewritten("run")

    def test_fetch_rewrites_remote_source_but_preserves_local_destination(self) -> None:
        original = str(Path.home() / "tree")
        error, scripts = self.invoke("fetch", original)
        self.assertEqual(error, f"rbox: rewrote local home path {original} to ~/tree; "
                         "quote ~ to silence this\n")
        self.assertIn('source="$HOME"/tree', "\n".join(scripts))
        self.assertTrue((self.root / "fetched").is_dir())

    def test_other_remote_paths_are_unchanged_and_silent(self) -> None:
        paths = ("~", "~/tree", "relative/tree", "/srv/tree", str(Path.home()) + "-other/tree")
        for action in ("sync", "exec", "run", "fetch"):
            for path in paths:
                with self.subTest(action=action, path=path):
                    error, scripts = self.invoke(action, path)
                    self.assertNotIn("rewrote local home path", error)
                    verb = {"sync": "mkdir -p -- ", "fetch": "source="}.get(action, "cd -- ")
                    self.assertIn(verb + jobs.remote_path(path), "\n".join(scripts))
                    if action == "fetch":
                        (self.root / "fetched").rmdir()

    def test_remote_path_keeps_local_absolute_paths_outside_cli(self) -> None:
        path = str(Path.home() / "tree")
        self.assertEqual(jobs.remote_path(path), shlex.quote(path))
