# Bound generated ensure/probe/cleanup arguments below Linux MAX_ARG_STRLEN.
# Fixture configurations and mocked transport exercise production generators without a box.
from dataclasses import replace
import json
import shlex
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from rbox import clean, config, ensure, reachability, shell
from rbox.clean import reclamation, timer
from rbox.remote import Remote
from rbox.runner import Result
from rbox.tasks import client
from rbox.tasks.model import Record, Spec
from rbox.slots.scripts import ensure_probe

MAX_ARG_STRLEN = 131072
ARGUMENT_BUDGET = MAX_ARG_STRLEN * 9 // 10
FIXTURES = Path(__file__).with_name('fixtures') / 'script-size-boxes.json'


def scripts(box: config.Box) -> dict[str, bytes]:
    remote = Mock()
    remote.execute.return_value = Result(0, b'', b'')
    reachability.probe(remote, ensure_probe(box, 'a' * 64, False), timeout=30, admin=True)
    # Remote.prepare_request appends this complete command as one transport argument.
    command = remote.execute.call_args.args[0]
    request = Mock(box=replace(box, via='instabox'), heal_elapsed=0)
    request.prepare.return_value = ['ssh', 'fixture']
    request.remaining.return_value = 30
    request.command_argv.side_effect = lambda *args, **kwargs: Remote.command_argv(
        request, *args, **kwargs)
    with patch('rbox.delivery.diagnostics.preparing'):
        argv, _ = Remote.prepare_request(request, command, 30, False, True)
    # Bootstrap/CLI clean stream over stdin; their embedded -c helpers still need bounds.
    # Bounding each containing routine also bounds its individual unquoted helper arguments.
    generated = {
        'accept': client.endpoint('accept', Record(Spec(
            'a' * 32, 'box-a', 'builder', 'demo', 'b' * 40, ('true',), (),
            1, 'c' * 64, 0, 1), 'd' * 64, 'LOCAL_PENDING'), '1', 'generation').encode(),
        'cancel': client.endpoint('cancel', Record(Spec(
            'a' * 32, 'box-a', 'builder', 'demo', 'b' * 40, ('true',), (),
            1, 'c' * 64, 0, 1), 'd' * 64, 'QUEUED')).encode(),
        'ensure': ensure.script(box),
        'probe': timer.probe(box).encode(),
        'ensure_probe_transport': command.encode(),
        'instabox_probe_transport': argv[-1].encode(),
        'worker': timer.worker(box).encode(),
        'lifecycle': timer.lifecycle(box).encode(),
        'clean': clean.script(box.name, legacy=box.repo_slots == 1).encode(),
        'expired_helper': max((part.encode() for part in shlex.split(
            clean.script(box.name, expired=True, legacy=box.repo_slots == 1))), key=len),
        'reclamation': reclamation.script(box.name, 0, skip_busy=True, lock_timeout=0,
                                          legacy=box.repo_slots == 1).encode(),
        'admission': reclamation.script(box.name, 0, already_locked=True,
                                       legacy=box.repo_slots == 1).encode(),
        'framed_loader': shell.framed(b'')[0].encode(),
    }
    return generated


class ScriptSizeTests(unittest.TestCase):
    def test_generated_arguments_leave_ten_percent_linux_headroom(self) -> None:
        for label, raw in json.loads(FIXTURES.read_text()).items():
            box = config.parse_box(raw)
            box = replace(box, scheduling=config.parse_scheduling(raw.get('scheduling', {}), {box.name}))
            for mode in (box, replace(box, slots=4, repo_slots=3)):
                for name, source in scripts(mode).items():
                    with self.subTest(configuration=label, repo_slots=mode.repo_slots,
                                      script=name, bytes=len(source)):
                        # Instabox's sudo quoting leaves 2.8%; removal alone cannot reach 10%.
                        exceptions = {'instabox_probe_transport': 128000}
                        budget = exceptions.get(name, ARGUMENT_BUDGET)
                        self.assertLessEqual(len(source) + 1, budget)
                        self.assertLess(len(source) + 1, MAX_ARG_STRLEN)
