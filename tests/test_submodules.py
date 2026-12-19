# Real Git submodule payload selection and recursive checkout regression tests.
# Uses unittest, fake transport and a local bash checkout E2E; no remote box needed.
import contextlib
import io
import os
import shlex
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import runner, submodules, transfer
from rbox.config import Box, BoxName
from rbox.remote import Remote
from clean_support import ABOVE_FLOOR_KIB
from shell_support import install_timeout, run_script


class SubmoduleTests(unittest.TestCase):
    def setUp(self) -> None:
        precondition = patch.object(transfer, "require", return_value="stamp")
        precondition.start()
        self.addCleanup(precondition.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"HOME": str(self.root),
                                 "XDG_STATE_HOME": str(self.root / "state")})
        environment.start()
        self.addCleanup(environment.stop)
        (self.root / ".rbox").mkdir()
        (self.root / ".rbox/stamp").write_text("stamp\n")
        self.box = Box(BoxName("box-a"))
        self.source = self.repository("source")
        leaf = self.repository("leaf")
        parent = self.repository("parent")
        self.add_submodule(parent, leaf, "nested child")
        self.commit(parent)
        self.parent_path = "lib/parent space's"
        self.add_submodule(self.source, parent, self.parent_path)
        self.add_submodule(self.source, leaf, "uninitialised")
        self.commit(self.source)
        self.git(self.source, "-c", "protocol.file.allow=always", "submodule", "update",
                 "--init", "--recursive")
        self.git(self.source, "submodule", "deinit", "-f", "--", "uninitialised")
        self.paths = [self.parent_path, self.parent_path + "/nested child"]
        self.heads = [self.git(self.source / path, "rev-parse", "HEAD").strip() for path in self.paths]
        self.payload = self.root / "payload"
        self.payload.mkdir()
        self.remote = Remote(self.box)

    def git(self, directory: Path, *args: str) -> str:
        return runner.run(["git", *args], cwd=directory).check().stdout.decode()

    def repository(self, name: str) -> Path:
        directory = self.root / name
        directory.mkdir()
        self.git(directory, "init", "-q")
        (directory / "file").write_text(name + "\n")
        self.commit(directory)
        return directory

    def commit(self, directory: Path) -> None:
        self.git(directory, "add", ".")
        self.git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture")

    def add_submodule(self, directory: Path, source: Path, path: str) -> None:
        self.git(directory, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), path)

    def prepare(self, previous: list[str], *, full: bool = False) -> None:
        response = ("\n".join(previous) + "\n").encode()
        with patch.object(self.remote, "execute", return_value=runner.Result(0, response)) as execute:
            submodules.prepare(self.remote, self.source, "~/remote tree", self.payload, full=full)
        execute.assert_called_once()
        command = execute.call_args.args[0]
        for path in self.paths:
            self.assertIn('"$HOME"/' + shlex.quote("remote tree") + "/" + shlex.quote(path), command)

    def test_manifest_preserves_recursive_order_and_skips_uninitialised(self) -> None:
        self.prepare(self.heads)
        expected = b"".join(os.fsencode(path) + b"\0" + head.encode() + b"\0"
                            for path, head in zip(self.paths, self.heads))
        self.assertEqual((self.payload / "submodules").read_bytes(), expected)
        self.assertEqual(list(self.payload.rglob("checkout.bundle")), [])
        self.assertEqual(list(self.payload.rglob("shallow")), [])

    def test_known_previous_head_creates_incremental_bundle(self) -> None:
        directory = self.source / self.parent_path
        (directory / "file").write_text("second\n")
        self.commit(directory)
        with patch.object(runner, "pipeline", wraps=runner.pipeline) as pipeline:
            self.prepare(self.heads)
        pipeline.assert_called_once_with(
            [["git", "bundle", "create", "-", self.heads[0] + "..HEAD"]],
            cwd=directory, output=self.payload / "sub/0/checkout.bundle")
        self.assertFalse((self.payload / "sub/0/shallow").exists())

    def test_missing_and_unknown_heads_use_depth_one_snapshots(self) -> None:
        with patch.object(runner, "run", wraps=runner.run) as run:
            self.prepare(["none", "f" * 40])
        clones = [call.args[0] for call in run.call_args_list if call.args[0][:2] == ["git", "clone"]]
        self.assertEqual(len(clones), 2)
        for index, clone in enumerate(clones):
            self.assertEqual(clone[:5], ["git", "clone", "--depth", "1", "--no-checkout"])
            self.assertEqual(clone[5], (self.source / self.paths[index]).as_uri())
            self.assertEqual((self.payload / f"sub/{index}/shallow").read_text().strip(), self.heads[index])
            self.assertTrue((self.payload / f"sub/{index}/checkout.bundle").is_file())

    def test_full_bundles_available_history_even_when_heads_match(self) -> None:
        with patch.object(transfer, "initial_bundle", wraps=transfer.initial_bundle) as initial:
            self.prepare(self.heads, full=True)
        self.assertEqual(initial.call_count, 2)
        for index, path in enumerate(self.paths):
            self.assertEqual(initial.call_args_list[index].args,
                             (self.source / path, self.payload / f"sub/{index}"))
            self.assertEqual((self.payload / f"sub/{index}/shallow").read_bytes(), b"")

    def test_dirty_worktrees_warn_once_each_without_shipping_edits(self) -> None:
        for index, path in enumerate(self.paths):
            directory = self.source / path
            (directory / "file").write_text("local edits\n")
            if index == 0:
                self.git(directory, "add", "file")
        with contextlib.redirect_stderr(io.StringIO()) as output:
            self.prepare(self.heads)
        warnings = output.getvalue().splitlines()
        self.assertEqual(len(warnings), 2)
        for path, warning in zip(self.paths, warnings):
            self.assertIn(path, warning)
            self.assertIn("not shipped", warning)
        self.assertEqual(list(self.payload.rglob("*.patch")), [])

    def test_invalid_remote_heads_and_wrong_answer_counts_are_rejected(self) -> None:
        for response in (b"bad\nnone\n", b"none\n", b"none\nnone\nextra\n", b"\nnone\n"):
            with self.subTest(response=response), patch.object(
                self.remote, "execute", return_value=runner.Result(0, response)
            ), self.assertRaisesRegex(RuntimeError, "Invalid remote.*HEAD"):
                submodules.prepare(self.remote, self.source, "~/tree", self.payload)

    def test_empty_manifest_needs_no_remote_probe(self) -> None:
        with patch.object(self.remote, "execute") as execute:
            submodules.prepare(self.remote, self.root / "leaf", "~/tree", self.payload)
        execute.assert_not_called()
        self.assertEqual((self.payload / "submodules").read_bytes(), b"")

    def test_superproject_diffs_all_ignore_submodules(self) -> None:
        with patch.object(submodules, "prepare"), patch.object(transfer, "prepare_bundle"), patch.object(
            transfer, "send_payload"
        ), patch.object(runner, "pipeline", wraps=runner.pipeline) as pipeline:
            transfer.sync(self.remote, str(self.source))
        self.assertEqual(pipeline.call_count, 4)
        for call in pipeline.call_args_list:
            self.assertIn("--ignore-submodules=all", call.args[0][0])

    def execute(self, command: str) -> runner.Result:
        return run_script(command, options=('-u',))

    def transfer(self, command: str, *, producers: list[list[str]], timeout: float,
                 data: bytes) -> runner.Result:
        incoming = runner.pipeline(producers, data=data).check().stdout
        script_size = int(incoming[:16], 16)
        archive = incoming[16 + script_size:]
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as payload:
            self.sent_files = payload.getnames()
            self.assertIn("submodules", payload.getnames())
            for name in ("index.patch", "work.patch"):
                stream = payload.extractfile(name)
                assert stream is not None
                self.assertNotIn(b"Subproject commit", stream.read())
        with tempfile.TemporaryDirectory() as temporary:
            flock = Path(temporary) / "flock"
            flock.write_text("#!/bin/sh\nexit 0\n")
            flock.chmod(0o755)
            install_timeout(Path(temporary), os.environ["PATH"])
            # Exercise admission cleanup independently of the host's available disk space.
            disk = Path(temporary) / "df"
            disk.write_text('#!/bin/bash\n'
                            'counter="${0%/*}/df-count"\n'
                            'n=$(cat "$counter" 2>/dev/null || echo 0)\n'
                            'n=$((n + 1)); echo "$n" > "$counter"\n'
                            f'free={ABOVE_FLOOR_KIB}; (( n >= 3 )) || free=1024\n'
                            'printf "Filesystem Blocks Used Available Capacity Mounted\\n'
                            'fixture 99999999 1 %s 1%% /\\n" "$free"\n')
            disk.chmod(0o755)
            environment = dict(os.environ, PATH=temporary + os.pathsep + os.environ["PATH"])
            return run_script(command, options=('-u',), data=incoming,
                              timeout=timeout, env=environment)

    def test_e2e_recursive_checkout_first_and_incremental_sync(self) -> None:
        destination = self.root / "remote tree"
        with patch.object(self.remote, "execute", side_effect=self.execute), patch.object(
            self.remote, "transfer", side_effect=self.transfer
        ), contextlib.redirect_stderr(io.StringIO()):
            transfer.sync(self.remote, str(self.source), str(destination))
            for index, path in enumerate(self.paths):
                self.assertEqual(self.git(destination / path, "rev-parse", "HEAD").strip(), self.heads[index])
                self.assertEqual((destination / path / "file").read_bytes(),
                                 (self.source / path / "file").read_bytes())
            self.assertFalse((destination / "uninitialised/file").exists())
            for path in self.paths:
                directory = self.source / path
                (directory / "file").write_text("updated commit\n")
                self.commit(directory)
                (directory / "file").write_text("not shipped\n")
                (destination / path / "junk").write_text("remove\n")
                (destination / path / "target").mkdir()
                (destination / path / "target/cache").write_text("keep\n")
            self.git(self.source, "add", self.parent_path)
            transfer.sync(self.remote, str(self.source), str(destination))
        for path in self.paths:
            self.assertEqual(self.git(destination / path, "rev-parse", "HEAD"),
                             self.git(self.source / path, "rev-parse", "HEAD"))
            self.assertEqual((destination / path / "file").read_text(), "updated commit\n")
            self.assertFalse((destination / path / "junk").exists())
            self.assertEqual((destination / path / "target/cache").read_text(), "keep\n")
        status = self.git(destination, "status", "--porcelain", "-z")
        self.assertEqual(status, " M " + self.parent_path + "\0")

    def test_e2e_committed_recursive_gitlinks_sync_without_cloning(self) -> None:
        destination = self.root / "remote tree"
        with patch.object(self.remote, "execute", side_effect=self.execute), patch.object(
            self.remote, "transfer", side_effect=self.transfer
        ), contextlib.redirect_stderr(io.StringIO()):
            transfer.sync(self.remote, str(self.source), str(destination))
            child = self.source / self.paths[1]
            (child / "file").write_text("advanced nested commit\n")
            self.commit(child)
            self.commit(self.source / self.parent_path)
            self.commit(self.source)
            with patch.object(runner, "run", wraps=runner.run) as run:
                transfer.sync(self.remote, str(self.source), str(destination))
        self.assertFalse(any(call.args[0][:2] == ["git", "clone"] for call in run.call_args_list))
        for path in [".", *self.paths]:
            self.assertEqual(self.git(destination / path, "rev-parse", "HEAD"),
                             self.git(self.source / path, "rev-parse", "HEAD"))
        self.assertEqual((destination / self.paths[1] / "file").read_text(), "advanced nested commit\n")
        self.assertEqual({name for name in self.sent_files if Path(name).name == "checkout.bundle"},
                         {"checkout.bundle", "sub/0/checkout.bundle", "sub/1/checkout.bundle"})

    def test_e2e_submodule_rewind_moves_head_without_a_bundle(self) -> None:
        destination = self.root / "remote tree"
        parent = self.source / self.parent_path
        with patch.object(self.remote, "execute", side_effect=self.execute), patch.object(
            self.remote, "transfer", side_effect=self.transfer
        ), contextlib.redirect_stderr(io.StringIO()):
            transfer.sync(self.remote, str(self.source), str(destination))
            (parent / "file").write_text("advanced parent commit\n")
            self.commit(parent)
            transfer.sync(self.remote, str(self.source), str(destination))
            self.assertEqual(self.git(destination / self.parent_path, "rev-parse", "HEAD"),
                             self.git(parent, "rev-parse", "HEAD"))
            self.git(parent, "checkout", "-q", "--detach", "HEAD^")
            with patch.object(runner, "run", wraps=runner.run) as run:
                transfer.sync(self.remote, str(self.source), str(destination))
        self.assertFalse(any(call.args[0][:2] == ["git", "clone"] for call in run.call_args_list))
        self.assertFalse(any(Path(name).name == "checkout.bundle" for name in self.sent_files))
        self.assertEqual(self.git(destination / self.parent_path, "rev-parse", "HEAD").strip(), self.heads[0])
        self.assertEqual((destination / self.parent_path / "file").read_text(), "parent\n")
