# Detached loop generation, stamp invalidation and ensure liveness wiring.
# Tests generated content and mocked transport only; never installs host services.
import contextlib
import hashlib
import io
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_core
from rbox import config, ensure, runner
from rbox.clean import timer
from rbox.remote import Remote


class GcTimerTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_framed_routine_preserves_stamp_installation_bytes(self) -> None:
        box = config.Box(config.BoxName("box-a"))
        canonical = timer.install(box, stamp_bytes=True)
        self.assertEqual(hashlib.sha256(canonical).hexdigest()[:12],
                         ensure.components(box)["reclamation"])
        self.assertNotEqual(canonical, timer.install(box))
        self.assertIn("<<'RBOX_GC_ROUTINE'", timer.worker(box))
        self.assertNotIn("/bin/bash --noprofile --norc -c", timer.worker(box))

    def test_version_is_hash_of_body_without_constant_line(self) -> None:
        source = timer.worker(self.box)
        versions = [line for line in source.splitlines(keepends=True) if line.startswith("GC_VERSION=")]
        self.assertEqual(len(versions), 1)
        body = source.replace(versions[0], "", 1)
        self.assertEqual(versions[0], f"GC_VERSION={hashlib.sha256(body.encode()).hexdigest()}\n")

    def test_loop_runs_hourly_with_random_delay_and_fixed_context(self) -> None:
        box = replace(self.box, min_free_gib=3)
        worker = timer.worker(box)
        self.assertIn('cd -- "$HOME"', worker)
        self.assertIn('sleep "$((3600 + RANDOM % 901))"', worker)
        self.assertIn('exec 6>>"$HOME/.rbox/gc.run"', worker)
        self.assertIn('flock -w 10 -E 75 6 || gc_status=$?', worker)
        self.assertIn('75) exit 0', worker)
        self.assertIn("min_free=3145728", worker)
        self.assertIn("flock -n 9 || exit 0", worker)
        self.assertNotIn("flock -s", worker)
        for source in (worker, timer.probe(box)):
            self.assertNotIn("systemctl", source)
            self.assertNotIn("/run/systemd", source)

    def test_stamp_tracks_floor_and_shipped_loop(self) -> None:
        original = ensure.stamp(self.box)
        self.assertNotEqual(original, ensure.stamp(replace(self.box, min_free_gib=3)))
        for method in ("worker", "lifecycle", "legacy_cleanup"):
            with patch.object(timer, method, return_value="changed"):
                self.assertNotEqual(original, ensure.stamp(self.box))

    def test_root_install_delegates_home_work_and_detaches_fixed_build_user_context(self) -> None:
        install = timer.install(self.box).decode()
        self.assertNotIn('chown', install)
        self.assertIn('/usr/sbin/runuser -u builder -- /usr/bin/env -i HOME="$HOME"', install)
        self.assertIn('USER=builder LOGNAME=builder PATH=', install)
        self.assertIn('setsid nohup /bin/bash --noprofile --norc "$HOME/.rbox/gc-loop.sh"', install)
        self.assertIn('os.closerange(3, os.sysconf("SC_OPEN_MAX"))', install)
        self.assertIn('gc_deadline=$((SECONDS + 15))', timer.lifecycle(self.box))
        self.assertNotIn("/run/systemd", install)
        bootstrap = ensure.bootstrap(self.box, original := ensure.stamp(self.box), False).decode()
        self.assertIn('runuser -u builder -- env -i ', bootstrap)
        self.assertLess(bootstrap.index("runuser -u builder"), bootstrap.index('exec 9>"$HOME/.rbox/lock"'))
        self.assertIn(original, bootstrap)
        result = runner.run(["/bin/bash", "-n"], data=bootstrap.encode())
        self.assertEqual(result.code, 0, result.stderr)

    def test_matching_stamp_repairs_loop_and_failure_cannot_mark_ensured(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, ensure.stamp(self.box).encode())) \
                as execute, contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote)
        self.assertIn('gc_alive && exit 0', execute.call_args.args[0])
        self.assertIn('setsid nohup', execute.call_args.args[0])
        remote.state.data.pop("ensure_stamp", None)
        remote.state.save()
        failure = runner.Result(1, stderr=b"rbox disk reclamation loop failed to start")
        with patch.object(remote, "execute", return_value=failure):
            with self.assertRaisesRegex(RuntimeError, "loop failed to start"):
                ensure.ensure(remote)
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_loop_uses_lock_liveness_and_closes_fd_for_every_child(self) -> None:
        for source in (timer.worker(self.box), timer.lifecycle(self.box)):
            for forbidden in ("kill", "gc.pid", "systemctl", "/run/systemd"):
                self.assertNotIn(forbidden, source)
            self.assertNotRegex(source, r"\bps\s")
        source = timer.worker(self.box)
        self.assertIn('6>&- || true', source)
        self.assertIn('sleep "$((3600 + RANDOM % 901))" 6>&-', source)
        self.assertIn('exec /bin/bash --noprofile --norc "$0" --locked', source)

    def test_force_updates_loop_without_signals_when_stamp_matches(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", side_effect=[
                runner.Result(0, ensure.stamp(self.box).encode()),
                runner.Result(0, b"ensure complete\n")]) as execute, \
             contextlib.redirect_stdout(io.StringIO()):
            ensure.ensure(remote, force=True)
        self.assertIn('if [ 1 = 0 ] && [ "$value" = ', execute.call_args_list[0].args[0])
        self.assertIn(b'mv -f -- "$gc_tmp" "$HOME/.rbox/gc-loop.sh"', execute.call_args.kwargs["data"])
        self.assertNotIn(b'kill -TERM', execute.call_args.kwargs["data"])
