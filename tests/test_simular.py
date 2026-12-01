# Simular configuration, control-plane and shared remote integration tests.
# Fixtures use box-d and a dummy machine; no network, real account or credentials.
import contextlib
import io
import json
import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import cli, config, discovery, fleet, pick, reachability, resolver, runner
from rbox.ensure import bootstrap, prune_after_ensure
from rbox.remote import Remote
from rbox.simular import api, settings, transport
from rbox.tailscale import prune
import test_core

MACHINE = "cb-000000000000"


class SimularTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.key = self.root / 'key'
        self.key.write_text('cb_fixture0000\n')
        self.key.chmod(0o600)
        self.cli = self.root / 'cli.js'
        self.cli.touch()
        self.raw: dict[str, object] = dict(name='box-d', via='simular', machine=MACHINE,
                                          user='builder', trust='low', repos=['demo'])
        config.config_path().write_text(
            f'[simular]\napi_key_file="{self.key}"\ncli="{self.cli}"\n'
            '[[box]]\nname="box-d"\nvia="simular"\nmachine="cb-000000000000"\n'
            'user="builder"\ntrust="low"\nrepos=["demo"]\n')
        self.box = config.load()[0]

    def test_config_validation_and_expansion(self) -> None:
        self.assertEqual((self.box.user, self.box.machine, self.box.repos), ('builder', MACHINE, ('demo',)))
        self.assertTrue(self.box.non_tailnet)
        for change in ({'user': 'user'}, {'user': 'root'}, {'trust': 'full'}, {'machine': 'bad'},
                       {'repos': []}, {'hiboss': {}}, {'after_ensure': []}, {'wake': {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                config.parse_box({**self.raw, **change})
        with patch.dict(os.environ, HOME=str(self.root)):
            value = settings.parse({'simular': {'api_key_file': '~/key', 'cli': '~/cli.js'}})
        self.assertEqual(value, settings.Settings(self.key, self.cli))
        for raw in ({}, {'simular': {}}, {'simular': {'api_key_file': 1, 'cli': 'x'}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                settings.parse(raw)

    def test_key_requires_exact_mode_and_safe_errors(self) -> None:
        self.assertEqual(settings.load_key(self.key), 'cb_fixture0000')
        for mode in (0o400, 0o640, 0o644, 0o700):
            self.key.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                settings.load_key(self.key)
        self.key.chmod(0o600)
        self.key.write_text('cb_fixture0000\nextra')
        with self.assertRaises(ValueError) as error:
            settings.load_key(self.key)
        self.assertNotIn('cb_fixture0000', str(error.exception))

    def test_missing_cli_names_configured_path(self) -> None:
        self.cli.unlink()
        with self.assertRaisesRegex(ValueError, str(self.cli)):
            transport.argv(self.box)
        with patch.object(cli, 'doctor_peers', return_value='fixture'), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.doctor(), 1)
        self.assertIn(str(self.cli), output.getvalue())

    def test_state_mapping_and_missing_identity(self) -> None:
        client = api.Client(self.key)
        for state in (*api.ONLINE, 'failed'):
            with patch.object(client, 'boxes', return_value=[{'box_id': MACHINE, 'state': state}]):
                peer = client.peer('box-d', MACHINE)
            self.assertEqual((peer.identity, peer.online), ((MACHINE, ''), state != 'failed'))
        with patch.object(client, 'boxes', return_value=[]), self.assertRaises(reachability.ProbeError) as error:
            reachability.discover(lambda: client.peer('box-d', MACHINE))
        self.assertEqual(error.exception.step, 'dns')

    def test_mcp_handshake_session_json_and_sse(self) -> None:
        body = {'boxes': [{'box_id': MACHINE, 'state': 'hibernated'}]}
        for structured in (True, False):
            response = {'result': {'structuredContent': body} if structured else
                        {'content': [{'text': json.dumps(body)}]}}
            third = json.dumps(response).encode()
            if not structured:
                third = b'event: message\ndata: {}\n\ndata: ' + third + b'\n\n'
            replies = [b'{"result":{}}', b'', third]
            records: list[tuple[dict[str, object], dict[str, str]]] = []
            def opened(req: object, timeout: int) -> Mock:
                records.append((json.loads(req.data), dict(req.header_items())))
                response = Mock()
                response.headers = {'Mcp-Session-Id': 'fixture-session'}
                response.read.return_value = replies.pop(0)
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                return response
            with patch.object(api.OPENER, 'open', side_effect=opened):
                self.assertEqual(api.Client(self.key).boxes(), body['boxes'])
            self.assertEqual([r[0]['method'] for r in records],
                             ['initialize', 'notifications/initialized', 'tools/call'])
            self.assertEqual(records[1][1]['Mcp-session-id'], 'fixture-session')
            self.assertEqual(records[2][0]['params'], {'name': 'box_list', 'arguments': {}})

    def test_control_plane_errors_and_redirects_are_safe(self) -> None:
        self.assertIsNone(api.NoRedirect().redirect_request(None, None, None, None))
        with patch.object(api.OPENER, 'open', side_effect=OSError('cb_fixture0000')):
            with self.assertRaisesRegex(RuntimeError, '^Simular MCP request failed$'):
                api.Client(self.key).boxes()
        for raw in (b'bad', b'{"error":"cb_fixture0000"}', b'[]'):
            with self.assertRaisesRegex(ValueError, '^Invalid Simular MCP response$'):
                api.decode(raw)

    def test_provider_discovery_tolerance_and_pruning(self) -> None:
        normal = replace(self.box, via='tailscale', name=config.BoxName('box-a'))
        down = Mock(side_effect=RuntimeError('offline'))
        self.assertEqual(discovery.status([normal, self.box], down), [])
        with patch.object(prune, 'inventory', side_effect=AssertionError('inventory')), patch.object(
            prune, 'status', side_effect=AssertionError('tailscale')
        ), patch('rbox.ensure.load_tailscale', side_effect=AssertionError('credentials')):
            self.assertEqual(prune.prune([self.box]), 0)
            prune.automatic_safe(self.box, [])
            prune_after_ensure(Remote(self.box))
            Remote(self.box).check_automatic()
        with patch('rbox.tailscale.prune.inventory', side_effect=RuntimeError('offline')), patch(
            'rbox.config.load_tailscale', return_value=Mock()
        ):
            self.assertEqual(discovery.devices([normal, self.box]), [])

    def test_remote_and_transfer_seam_never_receive_secret_environment(self) -> None:
        with patch.object(api.Client, 'boxes', return_value=[{'box_id': MACHINE, 'state': 'running'}]), patch(
            'rbox.simular.settings.shutil.which', return_value='/usr/bin/node'
        ), patch.object(runner, 'run', return_value=runner.Result(0)) as run, patch.object(
            runner, 'pipeline', return_value=runner.Result(0)
        ) as pipeline:
            remote = Remote(self.box)
            remote.execute('true').check()
            argv = run.call_args.args[0]
            self.assertIn('bridge.py', ' '.join(argv))
            self.assertNotIn('cb_fixture0000', ' '.join(argv))
            self.assertNotIn('env', run.call_args.kwargs)
            remote.transfer('cat', data=b'payload')
            self.assertEqual(pipeline.call_args.args[0][-1][-1], 'cat')
            self.assertEqual(pipeline.call_args.kwargs['data'], b'payload')
            remote.execute('id', admin=True)
            self.assertEqual(run.call_args.args[0][-2], 'admin')

    def test_policy_denied_does_not_retry_tailnet(self) -> None:
        with patch.object(Remote, 'prepare', return_value=['bridge']), patch.object(
            runner, 'run', return_value=runner.Result(1, stderr=b'tailnet policy does not permit')
        ), patch('rbox.remote.status', side_effect=AssertionError('tailscale')):
            self.assertEqual(Remote(self.box).execute('true').code, 1)

    def test_bootstrap_account_precedes_base_and_has_no_sudo_rights(self) -> None:
        source = bootstrap(self.box, 'fixture', False).decode()
        create = 'useradd -m -s /bin/bash -d /home/builder builder'
        self.assertIn(create, source)
        self.assertLess(source.index(create), source.index('apt-get'))
        self.assertNotIn('sudoers', source)
        self.assertNotIn('usermod', source)

    def test_cli_probe_reachability_and_auto_exclusion(self) -> None:
        with patch.object(api.Client, 'boxes', return_value=[{'box_id': MACHINE, 'state': 'absent'}]), patch(
            'rbox.simular.settings.shutil.which', return_value='/usr/bin/node'
        ), patch.object(cli, 'status', side_effect=AssertionError('tailscale')), patch.object(
            fleet.State, 'is_reset', return_value=False
        ), patch.object(fleet, 'attempt', return_value=fleet.BoxStatus('box-d', probe='ok')), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.doctor(), 0)
            self.assertEqual(cli.list_boxes(), 0)
            self.assertEqual(cli.status_boxes(), 0)
        self.assertEqual(pick.rank([self.box], [], Mock(side_effect=AssertionError('probe'))), [])
        with patch.object(Remote, 'execute', return_value=runner.Result(
            0, stderr=reachability.MARKER
        )):
            self.assertTrue(reachability.probe(Remote(self.box), 'true', timeout=5).started)

    def test_mixed_fleet_doctor_checks_missing_simular_cli(self) -> None:
        self.cli.unlink()
        normal = config.parse_box({'name': 'box-a'})
        with patch.object(cli, 'load', return_value=[normal, self.box]), patch.object(
            cli.shutil, 'which', return_value='/fixture/tailscale'
        ), patch.object(cli, 'doctor_peers', return_value='fixture'), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.doctor(), 1)
        self.assertIn(str(self.cli), output.getvalue())
