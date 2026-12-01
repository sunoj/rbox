# Isolated HiBoss bootstrap sessions with live node and GC fixture processes.
# Uses pipe delivery, fake administration commands and stdlib descriptor snapshots only.
import json
import os
import signal
import subprocess
import sys
from typing import TypedDict, cast
from unittest.mock import patch

from clean_support import CleanFixture
from gc_shell_support import alive, mock_gc, waitfor
from rbox import admin, config, ensure, hiboss, runner
from rbox.clean import timer
from shell_support import install_timeout

SNAPSHOT = '''import json, os
from pathlib import Path
def snapshot(name: str) -> None:
    descriptors: dict[str, list[int]] = {}
    for fd in range(3, 512):
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        descriptors[str(fd)] = [info.st_dev, info.st_ino, info.st_mode]
    home = Path(os.environ["HOME"])
    if not (home / name).exists():
        try:
            os.write(10, b"fixture saved stderr inherited\\n")
        except OSError:
            pass
    temporary = home / (name + ".tmp")
    temporary.write_text(json.dumps({"pid": os.getpid(), "fds": descriptors}))
    temporary.replace(home / name)
'''

NODE = ("#!/usr/bin/env python3\n" + SNAPSHOT + '''import threading
snapshot("node-ready")
threading.Event().wait(3600)
''').encode()


class DescriptorRecord(TypedDict):
    pid: int
    fds: dict[str, list[int]]


class EnsureSessionFixture(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        mock_gc(self)
        self.env.update(USER="builder", LOGNAME="builder", RBOX_TEST_ADMIN_BIN=str(self.bin))
        self.box = config.parse_box({"name": "box-a", "tools": {}})
        self.sessions: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.stop_sessions)
        self.addCleanup(self.stop_node)
        self.install_tools()
        self.node = self.payload()
        self.configure_scripts()

    def install_tools(self) -> None:
        self.tool("uname", "echo x86_64\n")
        self.tool("date", "printf '2026-01-01T00:00:00Z\\n'\n")
        self.tool("install", '''if [ "$1" = -d ]; then
    mkdir -p "${@: -1}"
else
    source="${@: -2:1}"
    target="${@: -1}"
    case "$target" in /usr/local/bin/*) target="$HOME/$(basename "$target")" ;; esac
    cp "$source" "$target"
fi
''')
        self.tool("python3", f'''if [ "${{1-}}" = /usr/local/bin/hiboss-node.py ]; then
    shift
    exec {sys.executable} "$HOME/hiboss-node.py" "$@"
fi
exec {sys.executable} "$@"
''')
        self.python_tool("runuser", SNAPSHOT + '''import subprocess, sys
arguments = sys.argv[4:]
node = "RBOX_BOX_NAME=box-a" in arguments
if node:
    snapshot("node-parent")
    arguments = ["PATH=" + os.environ["RBOX_TEST_ADMIN_BIN"] + ":" + value[5:]
                 if value.startswith("PATH=") else value for value in arguments]
    raise SystemExit(subprocess.call(arguments, close_fds=False))
os.execvp(arguments[0], arguments)
''')
        install_timeout(self.bin, self.env["PATH"])

    def python_tool(self, name: str, source: str) -> None:
        path = self.bin / name
        path.unlink(missing_ok=True)
        path.write_text(f"#!{sys.executable}\n" + source)
        path.chmod(0o755)

    def payload(self, identity: bool = True) -> hiboss.Environment:
        files = {name: (ensure.BOOTSTRAP / name).read_bytes() for name in (
            "hiboss-install.sh", "hiboss_work.py", "hiboss_definition.py")}
        files["hiboss-install.sh"] = files["hiboss-install.sh"].replace(
            b"/root/.config/hiboss/config.json", str(self.home / "absent-config.json").encode())
        # Wait for readiness instead of depending on the installer's one-second startup delay.
        files["hiboss-install.sh"] = files["hiboss-install.sh"].replace(
            b'sleep 1\npid=$(cat "$pid_file")', b'''deadline=$((SECONDS + 30))
while [ ! -f "$HOME/node-ready" ] && [ "$SECONDS" -lt "$deadline" ]; do sleep 1; done
pid=$(cat "$pid_file")''')
        files.update({"hiboss": b"synthetic executable", "hiboss-node.py": NODE})
        if identity:
            files["config.json"] = b'{"server":"https://example.ts.net","key":"synthetic"}'
        return hiboss.Environment(files)

    def configure_scripts(self) -> None:
        self.python_tool("gc-snapshot", SNAPSHOT + 'snapshot("gc-ready")\n')
        settings = (
            patch.dict(os.environ, {admin.OVERRIDE: str(self.bin), "HOME": str(self.home),
                                    "XDG_CONFIG_HOME": str(self.home / "config"),
                                    "XDG_STATE_HOME": str(self.home / "state"), "RBOX_CONFIG": ""}),
            patch.object(ensure, "script", side_effect=lambda box: timer.probe(box).encode()),
            patch.object(timer, "script", return_value='gc-snapshot\n'),
        )
        for setting in settings:
            setting.start()
            self.addCleanup(setting.stop)

    def execute(self, command: str, data: bytes | None = None) -> runner.Result:
        process = subprocess.Popen(["/bin/bash", "-c", command], env=self.env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.sessions.append(process)
        try:
            stdout, stderr = process.communicate(data, timeout=60)
        except subprocess.TimeoutExpired as error:
            info = self.read_record("node-parent") if (self.home / "node-parent").exists() else {}
            gc = self.read_record("gc-ready") if (self.home / "gc-ready").exists() else {}
            assert process.stdout is not None
            pipe = os.fstat(process.stdout.fileno())
            raise AssertionError(f"delivery did not reach EOF; loader exit={process.poll()}; "
                                 f"stdout pipe={[pipe.st_dev, pipe.st_ino, pipe.st_mode]}; "
                                 f"node parent={info}; gc child={gc}; output={error.output!r}") from error
        assert process.returncode is not None
        return runner.Result(process.returncode, stdout, stderr)

    def read_record(self, name: str) -> DescriptorRecord:
        return cast(DescriptorRecord, json.loads((self.home / name).read_text()))

    def assert_workers(self, *, node: bool, gc: bool) -> None:
        if node:
            waitfor(lambda: (self.home / "node-ready").exists())
            os.kill(self.read_record("node-ready")["pid"], 0)
            self.assertEqual(self.read_record("node-parent")["fds"], {})
            self.assertEqual(self.read_record("node-ready")["fds"], {})
        if gc:
            waitfor(lambda: (self.home / "gc-ready").exists())
            self.assertTrue(alive(self))
            self.assertEqual(self.read_record("gc-ready")["fds"], {})

    def stop_node(self) -> None:
        path = self.root / "hiboss-node.pid"
        if path.exists():
            try:
                os.killpg(int(path.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stop_sessions(self) -> None:
        for process in self.sessions:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
