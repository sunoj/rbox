# Client cancellation with observation-only journal reconciliation and bounded polling.
# Carries current shared-journal helpers so frozen old decoders never interpret a new state.
import argparse
import base64
import math
import sys
import time
import zlib
from pathlib import Path
from threading import Event


def runtime_source() -> str:
    root = Path(__file__).parent
    source = 'import sys, types\n'
    for name in ('tasks.model', 'observation_state', 'tasks.files', 'tasks.custody', 'store_identity',
                 'journal_rows', 'task_publication', 'tasks.store'):
        body = (root / (name.replace('.', '/') + '.py')).read_text()
        source += (f'm = types.ModuleType("rbox.{name}")\n'
                   f'sys.modules[m.__name__] = m\nexec({body!r}, m.__dict__)\n')
    return base64.b64encode(zlib.compress(source.encode())).decode()


def cancel(key: str, timeout: float = 30) -> tuple[dict[str, object], int]:
    from rbox.tasks import client
    from rbox.tasks.model import TERMINAL, object_json, wait_code
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Cancellation timeout must be positive and finite')
    try:
        record = client.journal().get(key)
    except ValueError as error:
        return {'error': str(error)}, 77
    if record.state == 'LOCAL_PENDING':
        return {'error': 'Undelivered task; use task-discard'}, 77
    if record.state in TERMINAL:
        return record.receipt(), wait_code(record.state, record.command_exit)
    deadline = time.monotonic() + timeout
    receipt = record.receipt()
    try:
        remote = client.remote_for(record)
        while True:
            with client.observation_lock(client.task_directory(key)):
                record = client.journal().get(key)
                result = remote.execute(client.endpoint('cancel', record),
                                        timeout=max(0.1, deadline - time.monotonic()))
                if result.code:
                    if client.transient(RuntimeError(f'command exited {result.code}: '
                                                     + result.stderr.decode(errors='replace'))):
                        raise OSError('Cancellation transport unreachable')
                    raw = object_json(result.stdout)
                    return {'error': str(raw.get('error', 'Cancellation refused'))}, 77
                raw = client.validate(record, object_json(result.stdout))
                receipt = client.remember(record, raw)
            if receipt['state'] in TERMINAL:
                return receipt, wait_code(str(receipt['state']), receipt['command_exit'])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return receipt, 75
            Event().wait(min(0.1, remaining))
    except (OSError, RuntimeError) as error:
        if not client.transient(error):
            raise
        print(f'rbox: cancellation unconfirmed: {error}', file=sys.stderr)
        return receipt, 75


def special(args: argparse.Namespace) -> int:
    import json
    if args.action == 'usage':
        from rbox import usage
        return usage.run(args)
    receipt, code = cancel(args.task, args.timeout)
    print(json.dumps(receipt, sort_keys=True))
    return code
