# Real child environment regressions across submitted-task runtime boundaries.
# Uses isolated stdlib fixtures; no services, network, downloads or vendor credentials.
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.tasks import client, receive, worker
from rbox.tasks.model import Record, Spec

NAMES = ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
CASES = ({}, dict.fromkeys(NAMES, "http://proxy.invalid:8080"),
         {"http_proxy": "lower", "HTTPS_PROXY": "upper", "no_proxy": "localhost,.invalid"},
         dict.fromkeys(NAMES, ""), dict.fromkeys(NAMES, "quote' \" $HOME $(false); `false`\n*"))
SENTINELS = {"BOX_TOKEN": "synthetic-token", "AWS_SECRET_ACCESS_KEY": "synthetic-secret",
             "ALL_PROXY": "http://excluded.invalid", "unrelated": "excluded"}
DUMP = "import json, os; print(json.dumps(dict(os.environ), sort_keys=True))\n"
REPO = Path(__file__).resolve().parents[1]


class ProxyRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.runtime = self.home / "runtime"
        for package in ("rbox", "rbox/tasks"):
            directory = self.runtime / package
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "__init__.py").write_text("")
        (self.runtime / "rbox/tasks/worker.py").write_text(DUMP)
        (self.runtime / "probe.py").write_text(DUMP)
        self.log = self.home / "worker.log"

    def expected(self, proxies: dict[str, str]) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": "/usr/local/bin:/usr/bin:/bin",
                "PYTHONPATH": str(self.runtime), **proxies}

    def check_child(self, raw: str, proxies: dict[str, str]) -> None:
        actual = json.loads(raw)
        # Python may coerce a missing locale on startup; this is not parent passthrough.
        actual.pop("LC_CTYPE", None)
        if sys.platform == "darwin":
            actual.pop("__CF_USER_TEXT_ENCODING", None)  # Added by macOS nohup.
        self.assertEqual(actual, self.expected(proxies))

    def run_harness(self, source: str, proxies: dict[str, str]) -> str:
        self.log.unlink(missing_ok=True)
        result = subprocess.run([sys.executable, "-I", "-c", source],
                                env={"HOME": str(self.home), **SENTINELS, **proxies},
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.log.read_text()

    def receiver_harness(self, source: str, filename: Path) -> str:
        # Wait on the actual child without running a long-lived supervisor fixture.
        return ("import subprocess\noriginal = subprocess.Popen\n"
                "def spawn(*args, **kwargs):\n"
                "    child = original(*args, **kwargs)\n"
                "    assert child.wait(timeout=10) == 0\n"
                "    return child\n"
                "subprocess.Popen = spawn\n"
                f"scope = {{'__name__': '__main__', '__file__': {str(filename)!r}}}\n"
                f"exec(compile({source!r}, '<receiver>', 'exec'), scope)\n"
                f"scope['spawn_service'](scope['Path']({str(self.log)!r}), "
                f"scope['Path']({str(self.runtime)!r}), 'probe.py')\n")

    def test_standalone_receiver_child_environment(self) -> None:
        filename = Path(receive.__file__).resolve()
        source = filename.read_text().rsplit('\nif __name__ == "__main__":', 1)[0]
        for proxies in CASES:
            with self.subTest(proxies=proxies):
                self.check_child(self.run_harness(self.receiver_harness(source, filename), proxies),
                                 proxies)

    def test_inlined_receiver_child_environment(self) -> None:
        spec = Spec("a" * 32, "box-a", "builder", "demo", "b" * 40, ("true",), (),
                    1, "c" * 64, 0, 1)
        # Assembly must not capture the caller's proxy values.
        with patch.dict(os.environ, {"http_proxy": "local-must-not-travel"}, clear=True):
            command = client.endpoint("inspect", Record(spec, "d" * 64, "RUNNING"))
        source = shlex.split(command)[2].rsplit('\nif __name__ == "__main__":', 1)[0]
        for proxies in CASES:
            with self.subTest(proxies=proxies):
                harness = self.receiver_harness(source, self.home / "absent/receive.py")
                self.check_child(self.run_harness(harness, proxies), proxies)

    def test_isolated_supervisor_child_environment(self) -> None:
        path = REPO / "rbox/launcher/supervisor.py"
        harness = ("import runpy\nfrom pathlib import Path\n"
                   f"scope = runpy.run_path({str(path)!r})\n"
                   f"assert scope['run_coordinator'](Path({str(self.home)!r}), "
                   f"Path({str(self.runtime)!r})) == 0\n")
        for proxies in CASES:
            with self.subTest(proxies=proxies):
                self.check_child(self.run_harness(harness, proxies), proxies)

    def test_worker_child_environment(self) -> None:
        for proxies in CASES:
            with self.subTest(proxies=proxies), \
                    patch.dict(os.environ, {**SENTINELS, **proxies}, clear=True), \
                    patch.object(Path, "home", return_value=self.home):
                environment = worker.environment(self.runtime)
                self.assertEqual(environment, self.expected(proxies))
                result = subprocess.run([sys.executable, "-I", "-c", DUMP],
                                        env=environment, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.check_child(result.stdout, proxies)


if __name__ == "__main__":
    unittest.main()
