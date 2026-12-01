# Component stamp regressions using fixture configs, private stdin and fake transport.
# Verifies stable installation identity, mismatch diagnostics and secret-free records.
import contextlib
import io
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import ensure, hiboss, runner
from rbox.remote import Remote
from rbox.stamps.policy import identity


class StampComponentsTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_identical_environment_across_versions_has_same_stamp(self) -> None:
        with patch.object(ensure, "__version__", "version-a"):
            first = ensure.stamp(self.box)
        with patch.object(ensure, "__version__", "version-b"):
            self.assertEqual(first, ensure.stamp(self.box))

    def mismatch(self, installed: dict[str, str], *, owned: bool = False) -> str:
        from rbox.stamps import digest
        actual = digest(installed)
        remote = Remote(self.box)
        if owned:
            remote.state.ensured(actual)
        writer = {**identity(self.box), "stamp": actual} if owned else {}
        detail = json.dumps(writer).encode() + b"\n" + json.dumps(installed).encode()
        responses = [runner.Result(0, actual.encode()), runner.Result(0, detail)]
        if owned:
            responses.append(runner.Result(0, detail))
            responses.append(runner.Result(0, ensure.stamp(self.box).encode()))
        with patch.object(remote, "execute", side_effect=responses), patch.object(remote, "heal"):
            if owned:
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    ensure.require(remote)
                return output.getvalue()
            with self.assertRaises(RuntimeError) as error:
                ensure.require(remote)
            return str(error.exception)

    def test_packages_change_names_only_packages_in_both_mismatch_paths(self) -> None:
        installed = ensure.components(replace(self.box, packages=("lld",)))
        for owned in (False, True):
            with self.subTest(owned=owned):
                message = self.mismatch(installed, owned=owned)
                self.assertIn("differs: packages", message)
                self.assertNotIn("differs: bootstrap", message)

    def test_component_order_is_stable_and_hiboss_addition_is_named(self) -> None:
        from rbox.stamps import digest
        from rbox.stamps.diagnostic import difference
        components = ensure.components(self.box)
        self.assertEqual(digest(components), digest(dict(reversed(list(components.items())))))
        with_hiboss = {**components, "hiboss": "a" * 12}
        self.assertEqual(difference(json.dumps(with_hiboss).encode(), components), "; differs: hiboss")

    def test_server_rotation_changes_only_hiboss_without_printing_secret(self) -> None:
        first = hiboss.Environment({"config.json": json.dumps({
            "server": "https://example.ts.net", "key": "synthetic-private-value"}).encode()})
        changed = hiboss.Environment({"config.json": json.dumps({
            "server": "https://example.ts.net/node", "key": "synthetic-private-value"}).encode()})
        installed = ensure.components(self.box, first)
        with patch.object(hiboss, "environment", return_value=changed):
            message = self.mismatch(installed)
        self.assertIn("differs: hiboss", message)
        self.assertNotIn("synthetic-private-value", message)

    def test_missing_components_uses_prefixes(self) -> None:
        actual = "a" * 64
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
                runner.Result(0, actual.encode()), runner.Result(0)]):
            with self.assertRaises(RuntimeError) as error:
                ensure.require(remote)
        message = str(error.exception)
        self.assertIn(ensure.stamp(self.box)[:12], message)
        self.assertIn(actual[:12], message)
        self.assertNotIn("differs:", message)
        from rbox.stamps.diagnostic import guard_script
        (self.root / ".rbox").mkdir()
        (self.root / ".rbox/stamp").write_text(actual)
        result = runner.run(["bash", "-s"], data=guard_script(
            ensure.stamp(self.box), ensure.components(self.box)).encode())
        self.assertEqual(result.code, 1)
        self.assertIn(actual[:12].encode(), result.stderr)
        self.assertIn(ensure.stamp(self.box)[:12].encode(), result.stderr)
        self.assertNotIn(b"differs:", result.stderr)

    def test_hiboss_change_writes_only_hashes_and_names_hiboss(self) -> None:
        def node(key: str) -> hiboss.Environment:
            return hiboss.Environment({"hiboss": b"fixture binary", "config.json": json.dumps(
                {"server": "https://example.ts.net", "key": key}).encode()})
        first, changed = node("synthetic-private-value"), node("rotated-synthetic-value")
        installed = ensure.components(self.box, first)
        self.assertNotEqual(ensure.stamp(self.box, first), ensure.stamp(self.box, changed))
        with patch.object(hiboss, "environment", return_value=changed):
            message = self.mismatch(installed)
            payload = ensure.bootstrap(self.box, ensure.stamp(self.box), True, node=True).decode()
        home = self.root / "remote-home"
        (home / ".rbox").mkdir(parents=True)
        start = payload.rindex("printf '%s\\n' ", 0, payload.index('> "$HOME/.rbox/stamp-components.json.tmp"'))
        end = payload.index("echo 'ensure complete'", start)
        result = runner.run(["bash", "-s"], data=(
            "set -eu\numask 077\nchown() { :; }\nrbox_release() { :; }\n" + payload[start:end]).encode(),
            env={**os.environ, "HOME": str(home)})
        self.assertEqual(result.code, 0, result.stderr.decode())
        record = (home / ".rbox/stamp-components.json").read_text()
        self.assertEqual(json.loads(record), ensure.components(self.box, changed))
        self.assertIn("differs: hiboss", message)
        for secret in ("synthetic-private-value", "rotated-synthetic-value"):
            self.assertNotIn(secret, record + message)
        for value in json.loads(record).values():
            self.assertRegex(value, r"^[0-9a-f]{12}$")
        self.assertLess(payload.index("flock -w"), payload.index("stamp-components.json.tmp"))
        self.assertFalse((home / ".rbox/stamp-components.json.tmp").exists())

    def test_streamed_locked_guard_names_changes_and_accepts_matching_stamp(self) -> None:
        from rbox.stamps import digest
        from rbox.stamps.diagnostic import guard_script
        installed = ensure.components(replace(self.box, packages=("lld",)))
        root = self.root / ".rbox"
        root.mkdir()
        (root / "stamp").write_text(digest(installed))
        (root / "stamp-components.json").write_text(json.dumps(installed))
        source = guard_script(ensure.stamp(self.box), ensure.components(self.box)).encode()
        result = runner.run(["bash", "-s"], data=source)
        self.assertEqual(result.code, 1)
        self.assertIn(b"differs: packages", result.stderr)
        (root / "stamp").write_text(ensure.stamp(self.box))
        self.assertEqual(runner.run(["bash", "-s"], data=source).code, 0)

    def test_invalid_remote_component_values_are_never_printed(self) -> None:
        from rbox.stamps.diagnostic import difference
        for raw in (b"not-json", b'[]', b'{"packages":"synthetic-private-value"}',
                    b'{"synthetic-private-value":"aaaaaaaaaaaa"}'):
            with self.subTest(raw=raw):
                self.assertEqual(difference(raw, ensure.components(self.box)), "")
