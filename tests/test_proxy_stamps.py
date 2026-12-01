# Simular bootstrap hash-to-shipment proofs: the stamp covers exactly the proxied bytes it ships.
# Non-Simular stamp stability is pinned by tests/test_arch.py; uses local shell probes only.
import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import ensure, stamps, toolchain
from rbox.config import Box, BoxName
from rbox.clean import timer
from test_proxy_environment import NAMES, execute


class ProxyStampTests(unittest.TestCase):
    def test_hashes_cover_exact_shipped_fragments_without_double_injection(self) -> None:
        box = Box(BoxName('box-d'), via='simular', tools={
            'rust': 'stable', 'node': '22', 'playwright': 'latest', 'foundry': 'stable'})
        with patch.object(stamps, 'encoded', wraps=stamps.encoded) as encoded:
            ensure.components(box)
        hashed = encoded.call_args_list[0].args[0]
        shipment = ensure.bootstrap(box, ensure.stamp(box), True)
        for name, digest in hashed.items():
            raw = ((ensure.BOOTSTRAP / name).read_bytes() if name != 'profile' else
                   toolchain.profile_script(box.user, (ensure.BOOTSTRAP / 'profile-path.py').read_bytes()))
            shipped = toolchain.bootstrap_bytes(box.via, raw)
            with self.subTest(fragment=name):
                self.assertEqual(hashlib.sha256(shipped).hexdigest(), digest)
                self.assertIn(shipped, shipment)
                self.assertEqual(toolchain.bootstrap_bytes(box.via, shipped), shipped)
        self.assertEqual(shipment.count(toolchain.proxy_env().encode()), 6)
        self.assertIn(timer.install(box), shipment)
        self.assertIn(b'useradd -m -s /bin/bash -d /home/builder builder', shipment)

    def test_base_source_boundaries_use_same_transform_for_hash_and_execution(self) -> None:
        box = Box(BoxName('box-d'), via='simular')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('base.sh', 'profile-path.py'):
                (root / name).write_bytes((ensure.BOOTSTRAP / name).read_bytes())
            with (root / 'base.sh').open('ab') as stream:
                stream.write(b'\nenv -i HOME="$HOME" /bin/true\n')
            with patch.object(ensure, 'BOOTSTRAP', root), \
                    patch.object(stamps, 'encoded', wraps=stamps.encoded) as encoded:
                ensure.components(box)
                hashed = encoded.call_args_list[0].args[0]
                shipped = toolchain.bootstrap_bytes(box.via, (root / 'base.sh').read_bytes())
                self.assertIn(shipped, ensure.script(box))
                self.assertEqual(hashlib.sha256(shipped).hexdigest(), hashed['base.sh'])
                for proxies in ({}, dict.fromkeys(NAMES, ''),
                                dict.fromkeys(NAMES, 'literal $HOME " $(false)\n*')):
                    child, _, _ = execute(shipped.decode(), proxies)
                    self.assertEqual({key: child[key] for key in NAMES if key in child}, proxies)
                    self.assertNotIn('BOX_TOKEN', child)
                plain = ensure.script(replace(box, via='tailscale'))
                self.assertIn((root / 'base.sh').read_bytes(), plain)
                self.assertNotIn(toolchain.proxy_env().encode(), plain)
