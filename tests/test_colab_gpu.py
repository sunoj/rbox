# Colab accelerators: a box may name a GPU that `ensure` requests when it allocates the runtime.
# The field is colab-only, limited to the CLI's variants, and part of the box's config hash.
import dataclasses
import os
import time
import unittest
from unittest.mock import patch

from rbox import config, ensure, reachability, runner
from rbox.remote import Remote
import colab_fakes
import test_core


class ColabGpuTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        binaries = colab_fakes.install(self.root)
        env = patch.dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}",
                         COLAB_FAKE_ROOT=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.box = config.load()[0]

    def test_gpu_is_a_colab_accelerator(self) -> None:
        raw = dict(name="box-e", via="colab", machine="rbox-box-e")
        self.assertEqual(config.parse_box(raw | {"gpu": "L4"}).accelerator, ("--gpu", "L4"))
        self.assertEqual(config.parse_box(raw).accelerator, ())
        for extra in ({"gpu": "V100"}, {"gpu": "l4"}, {"gpu": 4},
                      {"gpu": "L4", "via": "tailscale", "machine": ""}):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "gpu"):
                config.parse_box(raw | extra)

    def test_gpu_changes_the_config_hash_only_when_set(self) -> None:
        self.assertEqual(ensure.config_hash(dataclasses.replace(self.box, gpu="")), ensure.config_hash(self.box))
        self.assertNotEqual(ensure.config_hash(dataclasses.replace(self.box, gpu="A100")),
                            ensure.config_hash(self.box))

    def test_ensure_requests_the_gpu(self) -> None:
        box = dataclasses.replace(self.box, gpu="L4")
        sample = reachability.Sample(runner.Result(0, ensure.stamp(box, None).encode()), time.time(), True)
        with patch.object(reachability, "probe", return_value=sample):
            self.assertEqual(ensure.ensure(Remote(box)), 0)
        created = [row for row in colab_fakes.calls(self.root, "colab cli") if "new" in row]
        self.assertEqual(len(created), 1)
        new = created[0][created[0].index("new"):]
        self.assertEqual(new, ["new", "--gpu", "L4", "-s", box.machine])

    def test_allocation_waits_longer_than_other_cli_calls(self) -> None:
        from rbox.colab import session
        home = session.directory(self.box.name)
        with patch.object(runner, "run", return_value=runner.Result(0, b"")) as run:
            session.allocate(home, dataclasses.replace(self.box, gpu="L4"))
            session.invoke(home, ["sessions"])
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [600, 120])
        self.assertEqual(run.call_args_list[0].args[0][-5:], ["new", "--gpu", "L4", "-s", self.box.machine])


if __name__ == "__main__":
    unittest.main()
