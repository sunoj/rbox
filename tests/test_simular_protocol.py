# Framing regressions for independent streams, malformed data and marker collisions.
# Uses binary in-memory streams; real bridge/wrapper E2E lives in test_simular_bridge.
import base64
import hashlib
import io
import json
import unittest

from rbox.simular.protocol import Stream


class ProtocolTests(unittest.TestCase):
    def encoded(self, data: bytes, *, nonce: str = 'fixture', count: int | None = None,
                digest: str | None = None, code: int = 17) -> bytes:
        frames = [[nonce, 'data', base64.b64encode(data).decode()],
                  [nonce, 'end', len(data) if count is None else count,
                   digest or hashlib.sha256(data).hexdigest(), code]]
        return b''.join(json.dumps(frame).encode() + b'\n' for frame in frames)

    def test_binary_marker_collisions_are_plain_data(self) -> None:
        data = b'\x00\xff\n["fixture","end",0,"hash",0]\nbox: waking fixture\n'
        target = io.BytesIO()
        stream = Stream('fixture', target)
        stream.read(io.BytesIO(self.encoded(data)))
        self.assertTrue(stream.valid)
        self.assertEqual((target.getvalue(), stream.code), (data, 17))

    def test_bad_nonce_counts_digest_exit_or_extra_bytes_fail(self) -> None:
        cases = [self.encoded(b'x', nonce='other'), self.encoded(b'x', count=2),
                 self.encoded(b'x', digest='bad'), self.encoded(b'x', code=256),
                 self.encoded(b'x') + b'extra\n', self.encoded(b'x')[:-2], self.encoded(b'x')[:-1],
                 b'["fixture","data","!!!"]\n', b'["fixture","data",null]\n']
        for raw in cases:
            with self.subTest(raw=raw):
                stream = Stream('fixture', io.BytesIO())
                stream.read(io.BytesIO(raw))
                self.assertFalse(stream.valid)
                self.assertTrue(stream.done.is_set())

    def test_wake_notices_are_not_command_stderr(self) -> None:
        stream = Stream('fixture', io.BytesIO(), stderr=True)
        stream.read(io.BytesIO(b'box: waking box-d\nbox: box-d is starting\n' + self.encoded(b'error')))
        self.assertTrue(stream.valid)
        self.assertEqual(stream.target.getvalue(), b'error')
        stream = Stream('fixture', io.BytesIO(), stderr=True)
        stream.read(io.BytesIO(b'box: failed\n' + self.encoded(b'')))
        self.assertFalse(stream.valid)
