import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from awg_dev_api import ApiError
from mcp_gateway import GatewayBridge, McpGatewayServer, loopback_url, runtime_lock
from mcp_capture import CaptureStore, encoded_body, body_allowed
from session_operations import private_json


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.client = Mock()
        self.client.api.return_value = {'data': {'id': 'FNfixture', 'attributes': {'extension_point': 'route.request'}}}
        self.catalog = SimpleNamespace(tenant='tntFixture', client=self.client, operations=Mock())
        self.catalog.operations.account.return_value = {'tenantId': 'tntFixture', 'connected': True, 'scopes': ['agent-gateway:read'], 'secret': 'must-stay-local'}
        registry = SimpleNamespace(get=lambda env: self.catalog if env == 'sandbox' else None)
        self.bridge = GatewayBridge(registry, 'sandbox', self.temp.name, True)
        self.value = {'operation': 'create', 'tenantId': 'tntFixture', 'resource': 'functions', 'requestId': 'a' * 32,
                      'attributes': {'name': 'fixture', 'source': 'pass', 'extension_point': 'route.request'}}

    def tearDown(self): self.temp.cleanup()

    def test_account_excludes_secret(self):
        self.assertNotIn('secret', self.bridge.execute({'operation': 'account'}))

    def test_repair_requires_dev_tenant_and_write_opt_in(self):
        repair = Mock()
        repair.run.return_value = {'status': 'planned'}
        self.bridge.repair = repair
        value = {'operation': 'diagnose_capture', 'tenantId': 'tntFixture', 'captureId': 'CAP'+'a'*32}
        with self.assertRaises(ValueError): self.bridge.execute(value)
        self.bridge.environment = 'dev'
        self.bridge.registry = SimpleNamespace(get=lambda env: self.catalog)
        self.bridge.allow_writes = False
        self.assertEqual(self.bridge.execute(value)['status'], 'planned')
        repair.run.assert_called_once_with(value['captureId'], apply=False)
        with self.assertRaises(ValueError): self.bridge.execute({**value, 'operation': 'repair_capture'})
        self.bridge.allow_writes = True
        self.bridge.execute({**value, 'operation': 'repair_capture'})
        repair.run.assert_called_with(value['captureId'], apply=True)

    def test_mutation_scope_and_paths(self):
        for change in ({'tenantId': 'tntOther'}, {'resource': '../preferences'}, {'id': 'FNx?query=1'},
                       {'operation': 'delete'}, {'attributes': {'name': 'bad'}}, {'requestId': '../file'}):
            with self.assertRaises(ValueError): self.bridge.execute({**self.value, **change})
        self.client.api.assert_not_called()
        self.bridge.allow_writes = False
        with self.assertRaises(ValueError): self.bridge.execute(self.value)
        self.client.api.assert_not_called()

    def test_repeated_write_and_restart_do_not_duplicate(self):
        result = self.bridge.execute(self.value)
        self.assertEqual(result['status'], 'completed')
        self.assertNotIn('replayed', result)
        # A repeat returns the recorded result, marked as replayed (the mark is not persisted).
        self.assertEqual(self.bridge.execute(self.value), {**result, 'replayed': True})
        self.bridge = GatewayBridge(self.bridge.registry, 'sandbox', self.temp.name, True)
        self.assertEqual(self.bridge.execute(self.value), {**result, 'replayed': True})
        self.assertNotIn('replayed', json.loads(next((Path(self.temp.name) / 'operations').glob('*.json')).read_text()))
        self.client.api.assert_called_once()
        with self.assertRaises(ValueError): self.bridge.execute({**self.value, 'attributes': {**self.value['attributes'], 'name': 'changed'}})

    def test_timeout_is_not_retried(self):
        self.client.api.side_effect = TimeoutError('sensitive API data')
        result = self.bridge.execute(self.value)
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertNotIn('sensitive', json.dumps(result))
        self.assertEqual(self.bridge.execute(self.value), {**result, 'replayed': True})
        self.client.api.assert_called_once()

    def test_gateway_errors_do_not_echo_response_bodies(self):
        self.client.api.side_effect = ApiError(403, 'secret body')
        result = self.bridge.execute(self.value)
        self.assertEqual((result['status'], result['httpStatus']), ('rejected', 403))
        self.assertNotIn('secret', json.dumps(result))

    def test_new_binding_disabled_unless_explicit(self):
        self.bridge.execute({**self.value, 'resource': 'agent-gateway-adapter-destinations',
            'attributes': {'adapter': 'ADfixture', 'when': {'host': 'fixture.invalid'}, 'functions': [{'id': 'FNfixture'}]}})
        self.assertFalse(self.client.api.call_args.args[2]['enabled'])

    def test_dry_run_rejects_invoke_functions(self):
        self.client.api.return_value['data']['attributes']['extension_point'] = 'invoke'
        value = {**self.value, 'operation': 'dry_run', 'id': 'FNfixture', 'attributes': {'request': {'method': 'POST'}}}
        with self.assertRaises(ValueError): self.bridge.execute(value)
        self.assertEqual(self.client.api.call_count, 1)
        self.client.api.return_value['data']['attributes']['extension_point'] = 'route.request'
        self.bridge.execute(value)
        self.assertEqual(self.client.api.call_args.args[:2], ('POST', '/functions/FNfixture/invocations'))
        self.assertEqual(self.client.api.call_args.kwargs['kind'], 'function-invocations')

    def test_read_pagination_and_id(self):
        self.bridge.execute({'operation': 'read', 'tenantId': 'tntFixture', 'resource': 'agent-gateway-adapters', 'offset': 100})
        self.client.api.assert_called_once_with('GET', '/agent-gateway-adapters?limit=50&offset=100')

    def test_loopback_http_authorization(self):
        server = McpGatewayServer(self.bridge)
        try:
            headers = {'Authorization': 'Bearer ' + server.config['token'], 'Content-Type': 'application/json'}
            for extra in ({'Authorization': 'Bearer wrong'}, {'Origin': 'https://fixture.invalid'}, {'Origin': 'chrome-extension://' + 'a' * 32}, {'Host': 'localhost'}):
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(server.config['url'] + '/gateway', data=b'{"operation":"account"}', headers={**headers, **extra}))
                self.assertEqual(error.exception.code, 403)
            with urlopen(Request(server.config['url'] + '/gateway', data=b'{"operation":"account"}', headers=headers)) as response:
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertNotIn('secret', json.load(response))
        finally: server.close()

    def test_loopback_only(self):
        self.assertEqual(loopback_url('http://127.0.0.1:9222/'), 'http://127.0.0.1:9222')
        for value in ['http://localhost:9222', 'http://127.0.0.1:9222/path', 'http://user@127.0.0.1:9222', 'https://fixture.invalid:443', 'http://127.0.0.1:9222?token=secret']:
            with self.assertRaises(ValueError): loopback_url(value)

    def test_helper_runtime_lock(self):
        first = runtime_lock(self.temp.name)
        try:
            with self.assertRaises(ValueError): runtime_lock(self.temp.name)
        finally: first.close()
        runtime_lock(self.temp.name).close()

    def test_body_limits_report_omissions(self):
        meta = {'maxBodyBytes': 10, 'maxTotalBodyBytes': 12, 'capturedBodyBytes': 0, 'bodyErrors': 0}
        self.assertTrue(body_allowed(b'12345678', meta))
        self.assertFalse(body_allowed(b'123456', meta))
        self.assertFalse(body_allowed(b'1' * 11, meta))
        self.assertEqual((meta['capturedBodyBytes'], meta['bodyErrors']), (8, 2))

    def test_private_har_store_retains_sensitive_fields(self):
        store = CaptureStore(Path(self.temp.name) / 'captures')
        cid = 'CAP' + 'b' * 32
        har = {'log': {'_capture': {'unredacted': True}, 'entries': [{'request': {'headers': [{'name': 'Authorization', 'value': 'synthetic-fixture'}]}}]}}
        store.write(cid, har)
        self.assertEqual(store.read(cid), har)
        self.assertEqual(store.path(cid).stat().st_mode & 0o777, 0o600)
        self.assertEqual(store.listing()[0]['entries'], 1)
        with self.assertRaises(ValueError): store.read('../../account')
        self.assertEqual(encoded_body(b'\xff')['encoding'], 'base64')


class AdapterOperationTests(unittest.TestCase):
    """The adapter ops through the bridge and a real AdapterWorkflow, with stand-in profile/draft modules."""
    SOURCE = 'def process(request, ctx):\n    return request\n'

    def setUp(self):
        from adapter_deploy import AdapterWorkflow
        from capture_repair import CaptureRepair
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        session = root / 'sessions' / 'RSfixture.json'
        private_json(session, {'data': {'id': 'RSfixture', 'attributes': {'tokens': [
            {'format': 'card_number', 'value': 'standin-number'}, {'format': 'card_cvc', 'value': 'standin-cvc'},
            {'format': 'card_exp', 'value': 'not-a-card-field'}]}}})
        self.catalog = SimpleNamespace(tenant='tntFixture', client=Mock(), operations=Mock(),
                                       saved=lambda sid: root / 'sessions' / (sid + '.json'))
        self.registry = SimpleNamespace(get=lambda env: self.catalog)
        self.captures = root / 'captures'
        self.repair = CaptureRepair(self.registry, self.captures)
        self.adapt = AdapterWorkflow(self.registry, 'sandbox', self.captures)
        self.bridge = GatewayBridge(self.registry, 'sandbox', root / 'mcp', False, repair=self.repair, adapt=self.adapt)
        self.cid = 'CAP' + 'c' * 32
        self.write_capture({'stoppedAt': '2026-01-01T00:00:00Z',
                            'testContext': {'sessionId': 'RSfixture', 'environment': 'sandbox'}})
        self.profiles = []
        profile_module = SimpleNamespace(build_profile=lambda log, standins: self.profiles.append((log, standins))
                                         or {'version': 1, 'style': 'reveal', 'provider': {'name': 'fixture'}})
        draft_module = SimpleNamespace(draft=lambda profile, name=None: {
            'version': 1, 'style': profile['style'], 'name': name or 'fixture-pay',
            'sources': {'reveal.star': self.SOURCE}, 'session': {'allowed_hosts': ['pay.example']},
            'operations': [{'step': 'function', 'key': 'reveal', 'file': 'reveal.star',
                            'extension_point': 'route.request', 'sha256': 'drafted'}],
            'fixtures': [], 'unresolved': [], 'notes': []})
        modules = patch.dict('sys.modules', {'checkout_profile': profile_module, 'adapter_draft': draft_module})
        modules.start()
        self.addCleanup(modules.stop)
        # Bundles live next to the recordings, so the panel works with MCP off.
        self.folder = self.captures / 'adapters' / self.cid

    def write_capture(self, meta):
        private_json(self.captures / (self.cid + '.har'), {'log': {'_capture': meta, 'entries': []}})

    def call(self, operation, **values):
        return self.bridge.execute({'operation': operation, 'tenantId': 'tntFixture', 'captureId': self.cid, **values})

    def test_profile_is_read_only_and_works_in_sandbox_without_a_repair_policy(self):
        result = self.call('checkout_profile')
        self.assertEqual(result['profile']['style'], 'reveal')
        self.assertEqual(self.profiles[0][1], {'card_number': ['standin-number'], 'card_cvc': ['standin-cvc']})
        self.assertEqual((self.folder / 'profile.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.catalog.client.api.assert_not_called()

    def test_profile_rejects_bad_captures_and_tenants(self):
        with self.assertRaises(ValueError): self.call('checkout_profile', tenantId='tntOther')
        with self.assertRaises(ValueError): self.call('checkout_profile', captureId='../../account')
        with self.assertRaises(ValueError): self.call('checkout_profile', captureId='CAP' + 'd' * 32)
        self.write_capture({'testContext': {'sessionId': 'RSfixture'}})
        with self.assertRaises(ValueError): self.call('checkout_profile')
        self.write_capture({'stoppedAt': 'x', 'testContext': {}})
        with self.assertRaises(ValueError): self.call('checkout_profile')
        self.write_capture({'stoppedAt': 'x', 'testContext': {'sessionId': 'RSfixture', 'environment': 'live'}})
        with self.assertRaises(ValueError): self.call('checkout_profile')
        self.assertEqual(self.profiles, [])
        self.bridge.adapt = None
        with self.assertRaises(ValueError): self.call('checkout_profile')

    def test_draft_writes_private_sources_and_keeps_local_edits(self):
        result = self.call('adapter_draft', name='Fixture Pay')
        self.assertEqual(result['bundle']['name'], 'Fixture Pay')
        source = self.folder / 'sources' / 'reveal.star'
        self.assertEqual(source.read_text(), self.SOURCE)
        self.assertEqual(source.stat().st_mode & 0o777, 0o600)
        stored = json.loads((self.folder / 'bundle.json').read_text())
        self.assertNotIn('sources', stored)
        self.assertEqual((stored['sourceFiles'], stored['captureId']), (['reveal.star'], self.cid))
        again = self.call('adapter_draft')  # Unchanged sources may be drafted again.
        self.assertIs(again['edited'], False)
        self.assertRegex(again['bundleSha256'], r'^[0-9a-f]{64}$')
        source.write_text(self.SOURCE + '# edited by the coding agent\n')
        # Local edits are returned as they are on disk, never overwritten.
        edited = self.call('adapter_draft')
        self.assertIs(edited['edited'], True)
        self.assertIn('# edited', edited['bundle']['sources']['reveal.star'])
        self.assertIn('# edited', source.read_text())
        for name in ('../escape', 'x' * 64, 'colon:name', 7):
            with self.assertRaises(ValueError): self.call('adapter_draft', name=name)
        self.catalog.client.api.assert_not_called()

    def test_adapter_switches_are_narrow_and_reported(self):
        account = self.bridge.execute({'operation': 'account'})
        self.assertEqual((account['writesEnabled'], account['adapterDeployEnabled'], account['autoAdaptEnabled']),
                         (False, False, False))
        self.bridge.adapter_deploy = True  # ./awg adapt --review
        self.bridge.adapt = Mock()
        self.bridge.adapt.deploy.return_value = {'status': 'deployed'}
        self.assertEqual(self.call('adapter_deploy')['status'], 'deployed')
        with self.assertRaises(ValueError) as error: self.call('adapter_auto')
        self.assertIn('--auto-adapt', str(error.exception))
        # Neither switch grants generic gateway writes.
        with self.assertRaises(ValueError) as error:
            self.bridge.execute({'operation': 'create', 'tenantId': 'tntFixture', 'resource': 'functions', 'requestId': 'a' * 32,
                                 'attributes': {'name': 'x', 'source': 'pass', 'extension_point': 'route.request'}})
        self.assertIn('--mcp-write', str(error.exception))
        self.bridge.auto_adapt = True
        self.bridge.adapt.automatic.return_value = {'status': 'adapted'}
        self.assertEqual(self.call('adapter_auto')['status'], 'adapted')
        self.assertTrue(self.bridge.execute({'operation': 'account'})['autoAdaptEnabled'])

    def test_deploy_passes_the_reviewed_digest_and_the_unconfirmed_opt_in(self):
        self.bridge.adapter_deploy = True
        self.bridge.adapt = Mock()
        self.bridge.adapt.deploy.return_value = {'status': 'deployed'}
        self.call('adapter_deploy', enable=True, bundleSha256='b' * 64, retryUnconfirmed=True)
        self.bridge.adapt.deploy.assert_called_once_with(self.cid, enable=True, expected='b' * 64, retry_unconfirmed=True)
        for bad in ({'bundleSha256': 'short'}, {'retryUnconfirmed': 'yes'}):
            with self.assertRaises(ValueError): self.call('adapter_deploy', **bad)

    def test_deploy_needs_writes_sandbox_and_a_draft(self):
        with self.assertRaises(ValueError) as error: self.call('adapter_deploy')
        self.assertIn('--adapter-deploy', str(error.exception))
        self.bridge.adapter_deploy = self.bridge.auto_adapt = True
        with self.assertRaises(ValueError) as error: self.call('adapter_deploy')
        self.assertIn('Draft the adapter first', str(error.exception))
        with self.assertRaises(ValueError): self.call('adapter_deploy', enable='true')
        self.bridge.environment = self.adapt.environment = 'live'
        with self.assertRaises(ValueError) as error: self.call('adapter_deploy')
        self.assertIn('Sandbox', str(error.exception))
        with self.assertRaises(ValueError) as error: self.call('adapter_auto')
        self.assertIn('Sandbox', str(error.exception))
        self.catalog.client.api.assert_not_called()

    def test_adapter_auto_needs_its_switch_and_runs_the_automatic_path(self):
        with self.assertRaises(ValueError) as error: self.call('adapter_auto')
        self.assertIn('--auto-adapt', str(error.exception))
        self.bridge.allow_writes = True  # --mcp-write also allows it.
        self.bridge.adapt = Mock()
        self.bridge.adapt.automatic.return_value = {'status': 'needs-function'}
        self.assertEqual(self.call('adapter_auto'), {'status': 'needs-function'})
        self.bridge.adapt.automatic.assert_called_once_with(self.cid)

    def test_deploy_uses_sources_as_edited_on_disk(self):
        self.call('adapter_draft')
        edited = self.SOURCE + '# edited by the coding agent\n'
        (self.folder / 'sources' / 'reveal.star').write_text(edited)
        self.bridge.adapter_deploy = True
        with patch('adapter_deploy.deploy', return_value={'status': 'deployed'}) as deploy:
            result = self.call('adapter_deploy', enable=True)
        execute, catalog, environment, bundle = deploy.call_args.args
        options = deploy.call_args.kwargs
        self.assertEqual((catalog, environment, options['enable'], options['retry_unconfirmed']),
                         (self.catalog, 'sandbox', True, False))
        self.assertIs(options['cancel'], self.adapt.cancelled)
        self.assertEqual(options['ledger'].path, self.captures / 'adapters' / 'ledger.json')
        # Writes journal in the workflow's own bridge, which always allows writes: the caller gated them.
        self.assertTrue(execute.__self__.allow_writes)
        self.assertEqual(execute.__self__.directory, self.captures / 'adapters')
        self.assertEqual(bundle['sources'], {'reveal.star': edited})
        self.assertEqual(bundle['operations'][0]['sha256'], hashlib.sha256(edited.encode()).hexdigest())
        self.assertEqual(result, {'status': 'deployed', 'captureId': self.cid})
        self.assertEqual(json.loads((self.folder / 'deploy.json').read_text())['status'], 'deployed')

    def test_capture_repair_is_unchanged_outside_dev(self):
        with self.assertRaises(ValueError) as error:
            self.call('diagnose_capture')
        self.assertIn('DEV repair policy', str(error.exception))


if __name__ == '__main__': unittest.main()
