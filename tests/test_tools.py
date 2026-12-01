# Tool configuration, stamps, assembly and shell syntax without installations or remote access.
# Uses temporary config/bootstrap copies, substituted probes and bash's parse-only mode.
import contextlib
import io
import shutil
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, config, ensure, pick, runner, tools
import test_core


class ToolTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_absent_and_empty_tools_are_base_only(self) -> None:
        for entry in ('', '\ntools = {}'):
            config.config_path().write_text('[[box]]\nname="box-a"' + entry)
            box = config.load()[0]
            self.assertEqual(box.tools, {})
            payload = ensure.script(box)
            self.assertIn((ensure.BOOTSTRAP / "base.sh").read_bytes(), payload)
            for tool in tools.REGISTRY.values():
                self.assertNotIn((ensure.BOOTSTRAP / tool.script).read_bytes(), payload)
            for key in ("role", "rust", "foundry"):
                self.assertFalse(hasattr(box, key))

    def test_removed_keys_fail_loading_with_one_line_migration_message(self) -> None:
        for key in ("role", "rust", "foundry"):
            config.config_path().write_text(f'[[box]]\nname="box-a"\n{key}="stable"\n')
            with self.subTest(key=key), patch.object(runner, "run") as run:
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(cli.main(["ensure", "box-a"]), 1)
                self.assertEqual(output.getvalue(), f"rbox: box {key} moved into tools; remove {key}\n")
                run.assert_not_called()

    def test_unknown_tool_missing_dependency_and_non_tables_are_rejected(self) -> None:
        cases = [({"other": "stable"}, "Unknown tool: other"),
                 ({"playwright": "1.56.1"}, "playwright requires node"),
                 ([], "tools must be a table"), (None, "tools must be a table")]
        for value, message in cases:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                config.parse_box({"name": "box-a", "tools": value})

    def test_tools_load_in_registry_order_with_exact_versions(self) -> None:
        config.config_path().write_text('''[[box]]
name = "box-a"
tools = { playwright = "1.56.1", node = "22", foundry = "v1.3.5", rust = "nightly" }
''')
        box = config.load()[0]
        self.assertEqual(list(box.tools), list(tools.REGISTRY))
        self.assertEqual(list(box.tools.values()), ["nightly", "v1.3.5", "22", "1.56.1"])
        self.assertEqual(config.parse_box({"name": "box-a", "tools": {
            "node": "22.11.0", "playwright": "latest"}}).tools,
            {"node": "22.11.0", "playwright": "latest"})

    def test_invalid_versions_are_rejected(self) -> None:
        for value in (True, 22, "", "../version", "stable;id", "$(id)", "a b", "a\n"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "tools.rust"):
                config.parse_box({"name": "box-a", "tools": {"rust": value}})
        for name, version in (("node", "stable"), ("node", "22.11"), ("playwright", "1"),
                              ("playwright", "1.64.0-"), ("playwright", "1.64-alpha")):
            with self.subTest(name=name, version=version), self.assertRaisesRegex(ValueError, f"tools.{name}"):
                config.parse_box({"name": "box-a", "tools": {"node": "22", name: version}})
        prerelease = "1.64.0-alpha-1790635538000"
        self.assertEqual(config.parse_box({"name": "box-a", "tools": {"node": "22", "playwright": prerelease}})
                         .tools["playwright"], prerelease)

    def test_each_tool_version_and_shipped_script_changes_stamp(self) -> None:
        versions = {"rust": "stable", "foundry": "stable", "node": "22", "playwright": "1.56.1"}
        updates = {"rust": "nightly", "foundry": "v1.3.5", "node": "22.11.0", "playwright": "latest"}
        box = replace(self.box, tools=versions)
        expected = ensure.stamp(box)
        config_hash = ensure.config_hash(box)
        scripts = self.root / "bootstrap"
        shutil.copytree(ensure.BOOTSTRAP, scripts)
        base_only = replace(box, tools={})
        base_stamp = ensure.stamp(base_only)
        for name, tool in tools.REGISTRY.items():
            with self.subTest(name=name):
                changed = replace(box, tools={**versions, name: updates[name]})
                with patch.object(ensure, "script", return_value=b"fixed"):
                    self.assertNotEqual(ensure.stamp(box), ensure.stamp(changed))
                self.assertNotEqual(config_hash, ensure.config_hash(changed))
                path = scripts / tool.script
                original = path.read_bytes()
                with path.open("ab") as stream:
                    stream.write(b"\n# changed tool script\n")
                with patch.object(ensure, "BOOTSTRAP", scripts):
                    self.assertNotEqual(expected, ensure.stamp(box))
                    self.assertEqual(base_stamp, ensure.stamp(base_only))
                path.write_bytes(original)
        self.assertEqual(expected, ensure.stamp(replace(box, tools=dict(reversed(list(versions.items()))))))

    def test_base_and_each_tool_have_separate_subshells_in_registry_order(self) -> None:
        box = replace(self.box, tools={"playwright": "1.56.1", "node": "22",
                                      "foundry": "stable", "rust": "nightly"}, packages=("clang",))
        payload = ensure.script(box)
        expected: list[bytes] = []
        for name, args in [("base.sh", "builder clang"),
                           ("tools/rust.sh", "builder nightly"),
                           ("tools/foundry.sh", "builder stable"),
                           ("tools/node.sh", "builder 22"),
                           ("tools/playwright.sh", "builder 1.56.1")]:
            expected.append(f"\n(\nset -- {args}\n".encode() +
                            (ensure.BOOTSTRAP / name).read_bytes() + b"\n)\n")
        self.assertTrue(payload.startswith(b"".join(expected)))
        self.assertIn(b"RBOX_PROFILE_PATH", payload[len(b"".join(expected)):])
        self.assertEqual(runner.run(["bash", "-n"], data=ensure.bootstrap(box, "stamp", False)).code, 0)

    def test_every_bootstrap_shell_script_has_valid_bash_syntax(self) -> None:
        scripts = sorted(ensure.BOOTSTRAP.rglob("*.sh"))
        self.assertEqual({path.relative_to(ensure.BOOTSTRAP).as_posix() for path in scripts},
                         {"base.sh", "base-arch.sh", "hiboss-install.sh", *(tool.script for tool in tools.REGISTRY.values())})
        for path in scripts:
            with self.subTest(script=path.name):
                result = runner.run(["bash", "-n", str(path)])
                self.assertEqual(result.code, 0, result.stderr.decode())

    def test_rust_tool_installs_format_and_lint_components(self) -> None:
        script = (ensure.BOOTSTRAP / "tools/rust.sh").read_text()
        install = script.split('rustup" toolchain install', 1)[1].split("\n\"", 1)[0]
        for component in ("rustfmt", "clippy"):
            self.assertIn(f"--component {component}", install)

    def test_pick_requires_all_tools_before_any_probe(self) -> None:
        box = replace(self.box, tools={"rust": "stable", "node": "22"})
        other = config.parse_box({"name": "box-b", "tools": {"node": "22"}})
        with patch.object(pick, "load", return_value=[box, other]), patch.object(
            pick, "status", return_value=self.peers
        ), patch.object(pick, "probe", return_value=pick.Sample(False, True, 0, 10 * 1024 ** 2)) as probe:
            with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(
                io.StringIO()
            ) as error:
                self.assertEqual(cli.main(["pick", "--tool", "node", "--tool", "rust"]), 0)
            self.assertEqual(output.getvalue(), "box-a\n")
            self.assertEqual([call.args[0].name for call in probe.call_args_list], ["box-a"])
            self.assertIn("tools rust,node", error.getvalue())

    def test_pick_unknown_or_unavailable_tools_never_probes(self) -> None:
        for name, message in (("other", "Unknown tool: other"), ("node", "no eligible boxes")):
            with patch.object(pick, "status") as status, patch.object(pick, "probe") as probe:
                with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(
                    io.StringIO()
                ) as error:
                    self.assertEqual(cli.main(["pick", "--tool", name]), 1)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(error.getvalue(), f"rbox: {message}\n")
                status.assert_not_called()
                probe.assert_not_called()
