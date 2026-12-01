# Reproducible read-only measurement of delta creation for a supplied plain-tar pair.
# Writes scratch outputs in a temporary directory and checks exact reconstructed bytes.
import argparse
import json
import tempfile
import time
from pathlib import Path

from rbox.delivery.delta import apply_delta, make_delta
from rbox.tasks.files import digest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('base', type=Path)
    parser.add_argument('payload', type=Path)
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        patch = Path(temporary) / 'delta'
        rebuilt = Path(temporary) / 'rebuilt'
        started = time.perf_counter()
        make_delta(arguments.base, arguments.payload, patch)
        elapsed = time.perf_counter() - started
        size = arguments.payload.stat().st_size
        apply_delta(arguments.base, patch, rebuilt, size, digest(arguments.payload))
        assert rebuilt.read_bytes() == arguments.payload.read_bytes()
        print(json.dumps({'base_bytes': arguments.base.stat().st_size, 'payload_bytes': size,
                          'delta_bytes': patch.stat().st_size, 'compute_seconds': elapsed,
                          'identical': True}, sort_keys=True))


if __name__ == '__main__':
    main()
