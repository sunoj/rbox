# Real local bridge plus real remote wrapper exercised through a fake vendor rsh.
# Covers binary streams, truncation, stdin framing, sudo boundaries and pipeline cwd.
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import runner
from rbox.simular import bridge, transport

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = bytes(range(256)) * (20 * 1024 + 1)

# The fake vendor execs the real wrapper; fake sudo preserves the privilege argv in a log.
FAKE = '''import os, signal, sys, subprocess, threading
assert os.environ.pop("BOX_TOKEN") == "cb_fixture0000"
assert "cb_fixture0000" not in " ".join(sys.argv)
mode = sys.argv[1]
line = sys.argv[sys.argv.index("--") + 1]
if mode == "good":
    os.execl("/bin/bash", "bash", "-c", line)
# dash does not exec the last command of `sh -c`; kill the group so the wrapper itself dies.
p = subprocess.Popen(line, shell=True, stdin=sys.stdin.buffer, start_new_session=True,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
def copy(source, target, drop):
    pending = b""
    for data in iter(source.readline, b""):
        if drop and b'"end"' in data:
            os.killpg(p.pid, signal.SIGTERM)
            return
        if drop:
            target.write(pending); pending = data
        else:
            target.write(data)
        target.flush()
threads = [threading.Thread(target=copy, args=(p.stdout, sys.stdout.buffer, mode == "stdout")),
           threading.Thread(target=copy, args=(p.stderr, sys.stderr.buffer, mode == "stderr"))]
for t in threads: t.start()
for t in threads: t.join()
p.wait()
sys.exit(0)
'''


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = self.root / "key"
        self.key.write_text("cb_fixture0000\n")
        self.key.chmod(0o600)
        self.fake = self.root / "vendor.py"
        self.fake.write_text(FAKE)
        sudo = self.root / "sudo"
        sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SUDO_LOG"\n'
                        'while [ "$1" != bash ]; do shift; done\nexec "$@"\n')
        sudo.chmod(0o700)
        identity = self.root / "id"
        identity.write_text('#!/bin/sh\nexit "${MISSING_USER:-0}"\n')
        identity.chmod(0o700)
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                        SUDO_LOG=str(self.root / "sudo.log"))
        self.node = self.root / "node"
        self.node.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) +
                             ' "$1" good "${@:2}"\n')
        # Bash supports the argument slice used by this test-only node substitute.
        self.node.write_text(self.node.read_text().replace('/bin/sh', '/bin/bash'))
        self.node.chmod(0o700)

    def argv(self, command: str | None, role: str = "build") -> list[str]:
        args = [sys.executable, str(Path(bridge.__file__)), str(self.node), str(self.fake),
                str(self.key), "cb-000000000000", "builder", "box-d", role]
        return args + ([command] if command is not None else [])

    def run_bridge(self, command: str, data: bytes = b"", mode: str = "good",
                   role: str = "build") -> runner.Result:
        self.node.write_text(self.node.read_text().replace(' good ', f' {mode} '))
        return runner.run(self.argv(command, role), data=data, timeout=30, env=self.env,
                          cwd=self.root)

    def test_binary_over_four_mib_both_streams_and_nonzero_exit(self) -> None:
        script = 'import os; p=bytes(range(256))*(20*1024+1); os.write(1,p); os.write(2,p); exit(37)'
        result = self.run_bridge(shlex.join([sys.executable, '-c', script]))
        self.assertEqual((result.code, result.stdout, result.stderr), (37, PAYLOAD, PAYLOAD))
        self.assertIn('-n -u builder -H bash -c', (self.root / 'sudo.log').read_text())

    def test_dropped_stdout_tail_cannot_report_success(self) -> None:
        result = self.run_bridge(shlex.join([sys.executable, '-c',
            'import os; os.write(1, bytes(range(256)) * (20*1024+1))']), mode='stdout')
        self.assertEqual(result.code, 255)
        self.assertIn(b'stream truncated\n', result.stderr)

    def test_dropped_stderr_tail_cannot_report_success(self) -> None:
        result = self.run_bridge(shlex.join([sys.executable, '-c',
            'import os; os.write(2, bytes(range(256)) * (20*1024+1))']), mode='stderr')
        self.assertEqual(result.code, 255)
        self.assertIn(b'stream truncated\n', result.stderr)

    def test_binary_stdin_and_early_command_stdin_close(self) -> None:
        result = self.run_bridge('cat', PAYLOAD)
        self.assertEqual((result.code, result.stdout, result.stderr), (0, PAYLOAD, b''))
        result = self.run_bridge('exit 19', PAYLOAD)
        self.assertEqual((result.code, result.stderr), (19, b''))

    def test_admin_and_missing_user(self) -> None:
        self.assertEqual(self.run_bridge('true', role='admin').code, 0)
        self.assertIn('-n -H bash -c', (self.root / 'sudo.log').read_text())
        self.env['MISSING_USER'] = '1'
        result = self.run_bridge('true')
        self.assertEqual(result.code, 1)
        self.assertEqual(result.stderr, b'build user builder is missing; run rbox ensure box-d\n')

    def test_transfer_pipeline_runs_from_unrelated_cwd(self) -> None:
        result = runner.pipeline([[sys.executable, '-c', 'import os; os.write(1,b"payload")'],
                                  self.argv('cat')], cwd=self.root, env=self.env, timeout=20)
        self.assertEqual((result.code, result.stdout, result.stderr), (0, b'payload', b''))

    def test_interactive_shell_uses_tty_and_build_login_shell(self) -> None:
        with patch.object(bridge.subprocess, 'Popen') as call, patch.object(bridge, 'stop'):
            call.return_value.wait.return_value = 0
            bridge.main(self.argv(None)[2:])
        argv = call.call_args.args[0]
        self.assertIn('-t', argv)
        self.assertIn('sudo -n -u builder -H', argv[-1])
        self.assertIn('exec bash -l', argv[-1])
        self.assertNotIn('cb_fixture0000', ' '.join(argv))
        self.assertEqual(call.call_args.kwargs['env']['BOX_TOKEN'], 'cb_fixture0000')
        self.assertNotIn('BOX_TOKEN', os.environ)

    def test_command_with_inherited_terminal_stays_framed(self) -> None:
        child = unittest.mock.MagicMock()
        with patch.object(bridge.subprocess, 'Popen', return_value=child) as popen, patch.object(
            bridge, 'framed', return_value=0
        ), patch.object(bridge, 'stop'):
            bridge.main(self.argv('true')[2:])
        self.assertNotIn('-t', popen.call_args.args[0])
        self.assertEqual(popen.call_args.args[0][-1], bridge.remote_wrapper())
        self.assertNotIn('cb_fixture0000', bridge.remote_wrapper())

    def test_verified_exit_255_does_not_add_transport_diagnostic(self) -> None:
        result = self.run_bridge('exit 255')
        self.assertEqual((result.code, result.stdout, result.stderr), (255, b'', b''))

    def test_command_finishes_while_terminal_input_remains_open(self) -> None:
        import subprocess
        with subprocess.Popen(self.argv('printf finished'), env=self.env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            self.assertEqual(child.wait(timeout=5), 0)
            self.assertEqual(child.stdout.read(), b'finished')
            self.assertEqual(child.stderr.read(), b'')

    def test_independent_delayed_stderr_is_verified_before_ack(self) -> None:
        # Both streams are pumped concurrently; stdout completes before a large stderr write.
        script = 'import os; os.close(1); os.write(2, bytes(range(256))*(20*1024+1))'
        result = self.run_bridge(shlex.join([sys.executable, '-c', script]))
        self.assertEqual((result.code, result.stdout, result.stderr), (0, b'', PAYLOAD))

    def test_wrapper_accepts_ack_already_in_buffer_after_eof(self) -> None:
        import json
        from rbox.simular import wrapper
        frames = [['fixture', 'true'], ['fixture', 'eof'], ['fixture', 'ack']]
        data = b''.join(json.dumps(frame).encode() + b'\n' for frame in frames)
        result = runner.run([sys.executable, str(Path(wrapper.__file__))], data=data, timeout=5)
        self.assertEqual(result.code, 0)
        self.assertIn(b'"end"', result.stdout)
        self.assertIn(b'"end"', result.stderr)

    def test_invalid_home_stops_exact_generated_inner_shell(self) -> None:
        generated = transport.command('printf command-ran; printf second-command', 'builder', 'box-d')
        inner = shlex.split(generated)[-1]
        result = runner.run(['/bin/bash', '-c', inner],
                            env=dict(self.env, HOME='/dev/null/no-home'))
        self.assertNotEqual(result.code, 0)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'/dev/null/no-home', result.stderr)
