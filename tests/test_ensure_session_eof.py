# Regression coverage for delivery EOF while bootstrapped HiBoss and GC workers survive.
# Runs generated scripts under Bash nounset with fake administration and stdin/stdout pipes.
import contextlib
import io
from typing import cast
from unittest.mock import patch

from ensure_session_support import EnsureSessionFixture
from rbox import config, ensure, shell
from rbox.clean import timer
from rbox.remote import Remote

STAMP = "b" * 64
# Model a shell's saved stderr descriptor, in addition to the ordinary transport descriptors 0-2.
SAVED_STDERR = b"exec 10>&2\n"


class EnsureSessionEofTests(EnsureSessionFixture):
    def bootstrap_session(self, *, node: bool, gc: bool, extra_fds: bool = False) -> None:
        with patch.object(ensure, "script", return_value=timer.probe(self.box).encode() if gc else b""):
            source = ensure.bootstrap(self.box, STAMP, True, node=True, lock_timeout=30)
        source = SAVED_STDERR + source
        # Exercise arbitrary inherited descriptors as well as Bash's saved stderr descriptor.
        if extra_fds:
            source = b"exec 42>&1\nexec 43<&0\n" + source
        command, frame = shell.framed(source)
        result = self.execute(command + " 2>&1", frame + ensure.hiboss.payload(self.payload(node)))
        self.assertEqual(result.code, 0, (result.stdout, result.stderr))
        self.assertIn(b"ensure complete\n", result.stdout)
        self.assert_workers(node=node, gc=gc)

    def test_framed_bootstrap_reaches_eof_while_node_stays_alive(self) -> None:
        self.bootstrap_session(node=True, gc=False)

    def test_framed_bootstrap_reaches_eof_while_gc_stays_alive(self) -> None:
        self.bootstrap_session(node=False, gc=True)

    def test_both_workers_close_arbitrary_delivery_descriptors(self) -> None:
        self.bootstrap_session(node=True, gc=True, extra_fds=True)

    def test_ensure_returns_with_node_and_gc_still_running(self) -> None:
        remote = Remote(self.box)
        original_bootstrap = ensure.bootstrap

        def execute(command: str, **kwargs: object) -> ensure.Result:
            return self.execute(command, cast(bytes | None, kwargs.get("data")))

        def bootstrap(box: config.Box, expected: str, force: bool, *, node: bool = False,
                      lock_timeout: float | None = None, installed: dict[str, str] | None = None,
                      accepted: str | None = None, writer_guard: str = "") -> bytes:
            return SAVED_STDERR + original_bootstrap(
                box, expected, force, node=node, lock_timeout=lock_timeout,
                installed=installed, accepted=accepted, writer_guard=writer_guard)

        with patch.object(ensure.hiboss, "environment", return_value=self.node), \
                patch.object(ensure, "bootstrap", side_effect=bootstrap), \
                patch.object(remote, "execute", side_effect=execute), \
                patch.object(ensure, "State", return_value=remote.state), \
                patch.object(remote.state, "ensured") as ensured, \
                patch.object(ensure, "prune_after_ensure"), patch.object(ensure, "run_after_ensure"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ensure.ensure(remote, lock_timeout=30), 0)
        ensured.assert_called_once()
        self.assertIn("ensure complete", output.getvalue())
        self.assert_workers(node=True, gc=True)
