# Execute the eight clean-environment boundaries in Bash with a real env child.
# Stdlib-only fixtures intercept commands before downloads, root actions or box access.
import json
import os
import re
import shlex
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from rbox import ensure, jobs, runner, toolchain
from rbox.config import Box, BoxName
from rbox.remote import Remote
from rbox.tasks import agent
from rbox.tasks.model import Record, Spec

NAMES = ('http_proxy', 'https_proxy', 'no_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY')
KEY = 'a' * 32
PROXY_WORD = re.compile(r'\$\{(?:http_proxy|https_proxy|no_proxy|HTTP_PROXY|HTTPS_PROXY|NO_PROXY)\+"[^"\n]*"\}')
PROBE = 'import json,os,sys; print(json.dumps([dict(os.environ),sys.argv[1:]],sort_keys=True))'


def sources(provider: str = 'simular', explicit: tuple[str, ...] = ()) -> dict[str, str]:
    box = Box(BoxName('box-d'), via=provider, machine='cb-000000000000')
    spec = Spec(KEY, 'box-d', 'builder', 'demo', 'c' * 40,
                ('printf', '%s', 'argument with spaces', '$literal'), explicit, 4, 'b' * 64, 0, 1)
    remote = Remote(box)
    with patch.object(jobs, 'require', return_value='b' * 64), \
            patch.object(jobs.uuid, 'uuid4', return_value=Mock(hex=KEY)), \
            patch('rbox.job_records.remember_job'), \
            patch.object(jobs.exec_result, 'launch', return_value=runner.Result(0, KEY.encode())) as launch:
        jobs.start(remote, list(spec.command), repo='demo', env=list(explicit))
    result = {
        'ensure': ensure.bootstrap(box, 'b' * 64, True).decode(),
        'profile': toolchain.bootstrap_bytes(
            provider, toolchain.profile_script('builder', b'')).decode(),
        'jobs': launch.call_args.args[1],
        'agent': agent.script(Record(spec, 'b' * 64, 'PREPARING')),
    }
    for name in ('rust', 'node', 'playwright', 'foundry'):
        result[name] = toolchain.bootstrap_bytes(
            provider, (ensure.BOOTSTRAP / 'tools' / (name + '.sh')).read_bytes()).decode()
    return result


def boundary(source: str) -> str:
    source = source.replace('\\\n', ' ')
    line = next(line for line in source.splitlines() if 'env -i ' in line)
    line = line[line.index('env -i '):]
    return line.split('<<', 1)[0].split('> ', 1)[0].strip()


def execute(source: str, proxies: dict[str, str]) -> tuple[dict[str, str], list[str], bytes]:
    # The shell expands the real boundary; only its final command is replaced by a probe.
    intercept = '''env() {
    test "$1" = -i || return 90
    shift
    local assignments=()
    while [[ "$1" == *=* ]]; do assignments+=("$1"); shift; done
    command /usr/bin/env -i "${assignments[@]}" '''
    intercept += shlex.join([sys.executable, '-X', 'utf8', '-c', PROBE]) + ' "$@"\n}\n'
    setup = 'set -eu\nuser=builder; rust=stable; foundry=stable; version=latest\n'
    setup += f'job="$HOME/.rbox/jobs/{KEY}"; RBOX_SLOT=slot-fixture\nset -- install\n'
    environment = {'HOME': '/fixture', 'PATH': '/usr/bin:/bin', 'PLAYWRIGHT_BROWSERS_PATH': '/browsers',
                   'BOX_TOKEN': 'sentinel-box-token', 'AWS_SECRET_ACCESS_KEY': 'sentinel-aws',
                   'UNRELATED_CREDENTIAL': 'sentinel-secret', 'ALL_PROXY': 'sentinel-extra', **proxies}
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-c', setup + intercept + boundary(source)],
                            env=environment, capture_output=True, timeout=10, check=True)
    child, arguments = json.loads(result.stdout)
    return child, arguments, result.stdout


class ProxyEnvironmentTests(unittest.TestCase):
    def assert_boundaries(self, proxies: dict[str, str]) -> None:
        for name, source in sources().items():
            with self.subTest(site=name):
                child, arguments, _ = execute(source, proxies)
                baseline, baseline_args, _ = execute(PROXY_WORD.sub('', source), {})
                self.assertEqual(child, {**baseline, **proxies})
                self.assertEqual(arguments, baseline_args)
                self.assertEqual({key: child[key] for key in NAMES if key in child}, proxies)
                for key in ('BOX_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'UNRELATED_CREDENTIAL', 'ALL_PROXY'):
                    self.assertNotIn(key, child)
                self.assertEqual(child['HOME'], '/fixture')
                self.assertEqual(child['USER'], 'builder')
                self.assertEqual(child['LOGNAME'], 'builder')

    def test_all_set(self) -> None:
        self.assert_boundaries({name: 'http://127.0.0.1:3128' for name in NAMES})

    def test_all_unset(self) -> None:
        self.assert_boundaries({})

    def test_all_empty(self) -> None:
        self.assert_boundaries(dict.fromkeys(NAMES, ''))

    def test_mixed_unset_empty_and_set(self) -> None:
        self.assert_boundaries({'http_proxy': '', 'HTTPS_PROXY': 'http://127.0.0.1:3128', 'no_proxy': '*'})

    def test_hostile_values_are_literal_single_arguments(self) -> None:
        self.assert_boundaries({name: f'{name} \'"\n$(exit 83); `exit 84` $HOME * ? [abc] = end'
                                for name in NAMES})

    def test_unset_child_bytes_match_previous_boundary_for_every_provider(self) -> None:
        for provider in ('tailscale', 'instabox', 'simular'):
            for name, source in sources(provider).items():
                with self.subTest(provider=provider, site=name):
                    self.assertEqual(execute(source, {})[2], execute(PROXY_WORD.sub('', source), {})[2])

    def test_local_proxies_are_not_interpolated_during_generation(self) -> None:
        with patch.dict(os.environ, dict.fromkeys(NAMES, 'local-only-secret')):
            generated = sources()
        for source in generated.values():
            self.assertNotIn('local-only-secret', source)
        self.assert_boundaries({'https_proxy': 'remote-only'})

    def test_task_explicit_assignment_wins_and_command_arguments_survive(self) -> None:
        source = sources(explicit=('HTTP_PROXY=explicit value',))['agent']
        child, arguments, _ = execute(source, {'HTTP_PROXY': 'inherited'})
        self.assertEqual(child['HTTP_PROXY'], 'explicit value')
        self.assertEqual(arguments, ['printf', '%s', 'argument with spaces', '$literal'])

    def test_job_worker_explicit_assignment_wins(self) -> None:
        source = jobs.worker(KEY, '~', ['printf', '%s', '$literal'], ['HTTP_PROXY=explicit value'])
        exports = next(line for line in source.splitlines() if line.startswith('export '))
        fragment = 'env -i ' + toolchain.proxy_env() + ' /bin/bash -c ' + shlex.quote(
            exports + '\n' + shlex.join([sys.executable, '-X', 'utf8', '-c', PROBE, '$literal']))
        result = subprocess.run(['/bin/bash', '-eu', '-c', fragment],
                                env={'HTTP_PROXY': 'inherited'}, capture_output=True, check=True, timeout=10)
        child, arguments = json.loads(result.stdout)
        self.assertEqual(child['HTTP_PROXY'], 'explicit value')
        self.assertEqual(arguments, ['$literal'])

    def test_command_arguments_at_all_boundaries(self) -> None:
        expected = {
            'ensure': ['/bin/bash', '--noprofile', '--norc', '-c',
                       'cd -- "$HOME"; mkdir -p "$HOME/.rbox"; touch "$HOME/.rbox/lock"'],
            'profile': ['/usr/bin/python3', '-', toolchain.TOOLCHAIN],
            'jobs': ['/bin/bash', '--noprofile', '--norc', f'/fixture/.rbox/jobs/{KEY}/worker.sh'],
            'agent': ['printf', '%s', 'argument with spaces', '$literal'],
            'rust': ['bash', '-s', '--', 'stable'],
            'node': ['bash', '-s', '--', 'latest'],
            'playwright': ['bash', '-s', '--', 'latest', 'install'],
            'foundry': ['bash', '-s', '--', 'stable'],
        }
        for name, source in sources().items():
            with self.subTest(site=name):
                self.assertEqual(execute(source, dict.fromkeys(NAMES, ''))[1], expected[name])

    def test_non_simular_bootstrap_drops_proxies_but_runtime_keeps_them(self) -> None:
        proxies = dict.fromkeys(NAMES, 'remote proxy')
        for provider in ('tailscale', 'instabox'):
            for name, source in sources(provider).items():
                with self.subTest(provider=provider, site=name):
                    child, _, _ = execute(source, proxies)
                    expected = proxies if name in ('jobs', 'agent') else {}
                    self.assertEqual({key: child[key] for key in NAMES if key in child}, expected)
