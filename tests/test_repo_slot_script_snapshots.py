# Compare default generated scripts against SHA-256 fixtures captured from 2696dda.
# Freeze runtime inputs so any difference in script bytes fails the comparison.
import argparse
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from rbox import clean, config, ensure, exec_command, job_records, jobs, scheduling, transfer
from rbox.clean import reclamation, timer
from rbox.remote import Remote
from rbox.runner import Result
from rbox.slots.scripts import capacity_write, ensure_probe
from rbox.tasks import agent
from rbox.tasks.model import Record, Spec

JOB = 'a' * 32
HEAD = 'b' * 40
DIRECTORY = '~/.rbox/work/demo/' + HEAD
FIXTURE = Path(__file__).with_name('fixtures') / 'repo-slot-default-scripts.json'


def exec_scripts(remote: Remote, expected: str) -> dict[str, bytes]:
    args = argparse.Namespace(local='demo', to=DIRECTORY, untracked=False, jobs=2, env=['A=one'],
                              lock_timeout=5, timeout=60, cache_ttl=None)
    scripts: dict[str, bytes] = {}

    def sync(box_remote: Remote, local: str, destination: str, *, untracked: bool,
             lock_timeout: float, command: list[str], env: list[str]) -> str:
        scripts['exec-sync'] = transfer.checkout(destination, HEAD, lock_timeout,
                                                 box=box_remote.box, repo=local).encode()
        return destination

    with (patch.object(transfer, 'sync', side_effect=sync),
          patch.object(jobs, 'require', return_value=expected),
          patch.object(jobs, 'follow', return_value=0),
          patch.object(job_records, 'remember_job'),
          patch.object(scheduling, 'repo_key', return_value='demo'),
          patch.object(remote, 'execute', return_value=Result(0, JOB.encode())) as execute,
          contextlib.redirect_stderr(io.StringIO())):
        assert exec_command.execute(args, remote, ['true']) == 0
    scripts['exec-launch'] = execute.call_args.kwargs['data']
    return scripts


def generated(box: config.Box) -> dict[str, bytes]:
    remote = Remote(box)
    expected = ensure.stamp(box)
    spec = Spec(JOB, box.name, box.user, 'demo', HEAD, ('true',), (), 2, expected, 0, 1024 ** 3)
    worker = jobs.worker(JOB, DIRECTORY, ['true'], repo='demo')
    sources = {
        'job-worker': worker,
        'job-launch': jobs.launch_script(remote, JOB, 'demo', expected, worker, DIRECTORY, 2, 5),
        'sync': transfer.checkout(DIRECTORY, HEAD, 5, box=box, repo='demo'),
        'admission': scheduling.admission(box, 'demo', DIRECTORY),
        'maintenance': scheduling.maintenance(box, 'demo'),
        'ensure-probe': ensure_probe(box, expected, False),
        'ensure-writer': ensure.writer_script(box, expected),
        'ensure-stamp': expected,
        'capacity-file-writer': capacity_write(box),
        'timer-worker': timer.worker(box),
        'timer-lifecycle': timer.lifecycle(box),
        'timer-probe': timer.probe(box),
        'durable-worker': agent.script(Record(spec, 'c' * 64, 'PREPARING', token='fixture')),
        'reclamation': reclamation.script(box.name, 0, skip_busy=True, lock_timeout=0),
    }
    return {**{name: source.encode() for name, source in sources.items()},
            **exec_scripts(remote, expected), **clean_scripts(remote),
            'timer-install': timer.install(box), 'timer-stamp': timer.install(box, stamp_bytes=True),
            'ensure-script': ensure.script(box), 'bootstrap': ensure.bootstrap(box, expected, False),
            'bootstrap-node': ensure.bootstrap(box, expected, True, node=True)}


def clean_scripts(remote: Remote) -> dict[str, bytes]:
    with patch.object(remote, 'execute', return_value=Result(0, b'', b'')) as execute:
        clean.run(remote)
        ordinary = execute.call_args.kwargs['data']
        clean.run(remote, targets=('demo',))
        named = execute.call_args.kwargs['data']
        clean.run(remote, expired=True)
        expired = execute.call_args.kwargs['data']
    return {'clean': ordinary, 'clean-named': named, 'clean-expired': expired}


def script_hashes(repo_slots: dict[str, int]) -> dict[str, str]:
    raw = {'name': 'box-a', 'user': 'builder', 'slots': 3, 'tools': {'rust': 'stable'}, **repo_slots}
    with (tempfile.TemporaryDirectory() as home, patch.object(Path, 'home', return_value=Path(home)),
          patch.object(uuid, 'uuid4', return_value=uuid.UUID(hex=JOB)),
          patch('socket.gethostname', return_value='box-a'), patch('getpass.getuser', return_value='builder'),
          patch.object(ensure, 'SOURCE_REVISION', 'd' * 40)):
        return {name: hashlib.sha256(source).hexdigest()
                for name, source in generated(config.parse_box(raw)).items()}


class DefaultScriptSnapshots(unittest.TestCase):
    def test_default_generators_match_main_bytes(self) -> None:
        expected = json.loads(FIXTURE.read_text())['scripts']
        for mode in ({}, {'repo_slots': 1}):
            actual = script_hashes(mode)
            self.assertEqual(actual.keys(), expected.keys())
            for name, digest in expected.items():
                with self.subTest(mode=mode, generator=name):
                    self.assertEqual(actual[name], digest)
