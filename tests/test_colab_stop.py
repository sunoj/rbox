# `rbox stop`: a Colab box's runtime is released through the box's own session state.
# Covers release, an absent runtime, refused boxes and a stop the vendor did not honour.
import contextlib
import dataclasses
import io
import json
import os
import unittest
from unittest.mock import patch

from rbox import cli, config
from rbox.colab import session, stop
import colab_fakes
import test_core


class ColabStopTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        binaries = colab_fakes.install(self.root)
        env = patch.dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}",
                         COLAB_FAKE_ROOT=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.box = config.load()[0]

    def stop(self, *names: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["stop", *names])
        return code, out.getvalue()

    def stops(self) -> list[list[str]]:
        return [row for row in colab_fakes.calls(self.root, "colab cli") if "stop" in row]

    def test_stop_releases_the_runtime_in_the_box_state(self) -> None:
        colab_fakes.runtime(self.box)
        code, out = self.stop("box-e")
        self.assertEqual((code, out.strip()), (0, "box-e: Colab runtime stopped"))
        state = session.directory("box-e") / "sessions.json"
        self.assertEqual([row[row.index("stop"):] for row in self.stops()], [["stop", "-s", "rbox-box-e"]])
        self.assertTrue(all(row[:2] == ["--config", str(state)] for row in self.stops()))
        self.assertNotIn(self.box.machine, json.loads(state.read_text()))

    def test_stop_without_a_runtime_changes_nothing(self) -> None:
        code, out = self.stop("box-e")
        self.assertEqual((code, out.strip()), (0, "box-e: no Colab runtime"))
        self.assertEqual(self.stops(), [])

    def test_stop_fails_when_the_runtime_is_still_listed(self) -> None:
        colab_fakes.runtime(self.box)
        (self.root / "stop-ignored").touch()
        code, out = self.stop("box-e")
        self.assertEqual(code, 1)
        self.assertIn("still listed after stop", out)

    def test_stop_refuses_unknown_and_non_colab_boxes(self) -> None:
        self.assertEqual(self.stop("box-z")[0], 1)
        tailnet = dataclasses.replace(self.box, name="box-a", via="tailscale")
        with self.assertRaisesRegex(ValueError, "not a Colab box"):
            stop.run({"box-a": tailnet}, "box-a")
        self.assertEqual(self.stops(), [])


if __name__ == "__main__":
    unittest.main()
