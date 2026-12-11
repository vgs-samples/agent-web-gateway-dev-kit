import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from adapter_deploy import AUTOMATIC_RESULT, Ledger, card_like_hosts, deploy, review_reasons
from awg_dev_api import ApiError
from mcp_gateway import GatewayBridge

SOURCE = 'def process(request, ctx):\n    return request\n'
SHA = hashlib.sha256(SOURCE.encode()).hexdigest()
COLLECTIONS = ('functions', 'agent-gateway-adapters', 'agent-gateway-destinations', 'agent-gateway-adapter-destinations',
               'agent-gateway-registry')


class FakeTenant:
    """An in-memory gateway API with the response shapes the bridge sees. Nothing leaves the process."""
    def __init__(self):
        self.rows = {name: [] for name in COLLECTIONS}
        self.calls, self.fail, self.invocation_status, self.counter = [], {}, 'succeeded', 0
        self.ignore_paging, self.adapter_versions = False, True  # Behaviours the real API might show.
        self.reveal_sessions = {}  # GET /reveal-sessions/{id} attributes, by session id.

    def new_id(self, prefix):
        self.counter += 1
        return f'{prefix}fixture{self.counter}'

    def find(self, resource, rid):
        row = next((row for row in self.rows[resource] if row['id'] == rid), None)
        if row is None:
            raise ApiError(404, 'not found')
        return row

    def delete_everything(self):
        for name in COLLECTIONS:
            self.rows[name] = []

    def api(self, method, path, attrs=None, kind=None):
        self.calls.append((method, path))
        for (fail_method, prefix), error in self.fail.items():
            if method == fail_method and path.startswith(prefix):
                if isinstance(error, list):  # One outcome per call, None lets the call through.
                    error = error.pop(0) if error else None
                if callable(error) and not isinstance(error, BaseException):
                    error = error()  # A side effect (for example another client's create), then its error.
                if error is not None:
                    raise error
        parts = urlsplit(path).path.strip('/').split('/')
        resource = parts[0]
        if method == 'GET' and resource == 'reveal-sessions':
            if parts[-1] not in self.reveal_sessions:
                raise ApiError(404, 'not found')
            return {'data': {'id': parts[-1], 'attributes': copy.deepcopy(self.reveal_sessions[parts[-1]])}}
        if method == 'GET':
            if len(parts) == 1:
                query = dict(item.split('=') for item in urlsplit(path).query.split('&') if item)
                offset, limit = int(query.get('offset', 0)), int(query.get('limit', 50))
                if self.ignore_paging:
                    return {'data': copy.deepcopy(self.rows[resource])}
                return {'data': copy.deepcopy(self.rows[resource][offset:offset + limit])}
            return {'data': copy.deepcopy(self.find(resource, parts[1]))}
        if resource == 'functions' and len(parts) == 3:
            return {'data': {'id': self.new_id('FI'), 'attributes': {'status': self.invocation_status}}}
        if method == 'PATCH':
            row = self.find(resource, parts[1])
            row['attributes'].update(attrs)
            return {'data': copy.deepcopy(row)}
        if resource == 'agent-gateway-adapters' and len(parts) == 2:
            row = self.find(resource, parts[1])
            row['attributes'].update(functions=attrs['functions'], version=row['attributes']['version'] + 1)
            return {'data': copy.deepcopy(row)}
        prefix = {'functions': 'FN', 'agent-gateway-adapters': 'AD', 'agent-gateway-destinations': 'AGD',
                  'agent-gateway-adapter-destinations': 'AX'}[resource]
        values = dict(attrs)
        if resource == 'functions':
            values['sha256'] = hashlib.sha256(values['source'].encode()).hexdigest()
        if resource == 'agent-gateway-adapters':
            values.update(owner='tenant', **({'version': 1} if self.adapter_versions else {}))
        row = {'id': self.new_id(prefix), 'attributes': values}
        self.rows[resource].append(row)
        return {'data': copy.deepcopy(row)}

    def writes(self):
        return [call for call in self.calls if call[0] != 'GET']


def bundle(**changes):
    value = {
        'version': 1, 'style': 'reveal', 'name': 'fixture-pay', 'spec': None,
        'sources': {'reveal.star': SOURCE},
        'session': {'allowed_hosts': ['shop.example', 'pay.example']},
        'operations': [
            {'step': 'destination', 'host': 'pay.example', 'action': 'guarded'},
            {'step': 'function', 'key': 'reveal', 'file': 'reveal.star', 'extension_point': 'route.request', 'sha256': SHA},
            {'step': 'adapter', 'name': 'fixture-pay'},
            {'step': 'binding', 'key': 'reveal-1-pay-example', 'function': 'reveal',
             'when': {'host': 'pay.example', 'method': 'POST', 'path': '/v1/tokens'},
             'inputs': {'pan': 'card_number'}, 'enabled': True},
        ],
        'fixtures': [
            {'name': 'non-card', 'expect': 'passthrough', 'request': {'method': 'GET', 'url': 'https://pay.example/health', 'headers': {}, 'body': ''}},
            {'name': 'card', 'expect': 'reveal', 'request': {'method': 'POST', 'url': 'https://pay.example/v1/tokens', 'headers': {}, 'body': 'synthetic'}},
        ],
        'unresolved': [], 'notes': []}
    value.update(changes)
    return value


class AdapterDeployTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tenant = FakeTenant()
        self.catalog = SimpleNamespace(tenant='tntFixture', client=self.tenant)
        self.registry = SimpleNamespace(get=lambda env: self.catalog)
        self.bridge = GatewayBridge(self.registry, 'sandbox', self.temp.name, True)
        self.ledger = Ledger(Path(self.temp.name) / 'ledger.json')  # Adapters this tool created, across runs.

    def run_deploy(self, value=None, **options):
        options.setdefault('ledger', self.ledger)
        return deploy(self.bridge.execute, self.catalog, 'sandbox', value or bundle(), **options)

    def two_bindings(self):
        value = bundle()
        value['operations'].append({'step': 'binding', 'key': 'reveal-2-pay-example', 'function': 'reveal',
                                    'when': {'host': 'pay.example', 'method': 'POST', 'path': '/v1/cards'},
                                    'inputs': {'pan': 'card_number'}})
        return value

    def binding_rows(self):
        return {row['id']: row['attributes']['enabled'] for row in self.tenant.rows['agent-gateway-adapter-destinations']}

    def test_destination_exists_conflict_reuses_the_destination(self):
        def created_elsewhere():  # Another client created it between our read and our create.
            self.tenant.rows['agent-gateway-destinations'].append({'id': 'AGDother', 'attributes': {
                'host_pattern': 'pay.example', 'action': 'guarded'}})
            return ApiError(409, 'destination_exists')
        self.tenant.fail[('POST', '/agent-gateway-destinations')] = [created_elsewhere]
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual((result['destinations'][0]['id'], result['destinations'][0]['outcome']), ('AGDother', 'reused'))

    def test_destination_conflict_without_a_readable_match_still_stops(self):
        self.tenant.fail[('POST', '/agent-gateway-destinations')] = ApiError(409, 'destination_exists')
        self.assertEqual(self.run_deploy()['status'], 'rejected')

    def test_an_inherited_registry_destination_is_used_and_never_overridden(self):
        self.tenant.rows['agent-gateway-registry'].append({'id': 'REGpay', 'attributes': {
            'host_pattern': '*.example', 'action': 'trust'}})
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(result['destinations'][0], {'host': 'pay.example', 'id': None, 'outcome': 'inherited',
                                                     'hostPattern': '*.example', 'action': 'trust'})
        self.assertNotIn(('POST', '/agent-gateway-destinations'), self.tenant.writes())
        self.tenant.rows['agent-gateway-registry'][0]['attributes']['action'] = 'block'
        self.assertEqual(self.run_deploy()['status'], 'blocked')

    def test_an_unreadable_registry_is_ignored(self):
        self.tenant.fail[('GET', '/agent-gateway-registry')] = ApiError(404, 'not found')
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(result['destinations'][0]['outcome'], 'created')

    def test_cosmetic_differences_in_the_echo_cause_no_patch(self):
        self.run_deploy()
        binding = self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']
        binding['when'] = {'path': '/v1/tokens', 'method': 'post', 'host': 'PAY.example', 'extra': 1}
        binding['adapter_version'] = '1'
        binding['functions'] = [{'id': 'FNfixture2', 'position': 0,
                                 'inputs': {'pan': {'value': 'card_number', 'from': None, 'note': 'x'}}}]
        binding['functions'][0]['inputs'] = {'pan': 'card_number'}
        self.tenant.rows['agent-gateway-adapters'][0]['attributes']['functions'] = [{'id': 'FNfixture2', 'name': 'x'}]
        writes = len(self.tenant.writes())
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(len(self.tenant.writes()), writes)
        self.assertEqual((result['adapter']['outcome'], result['bindings'][0]['outcome']), ('reused', 'reused'))

    def test_a_version_write_the_tenant_does_not_show_is_not_repeated(self):
        self.run_deploy()
        edited = bundle(sources={'reveal.star': SOURCE + '# edited\n'})
        self.assertEqual(self.run_deploy(edited)['adapter']['outcome'], 'versioned')
        self.tenant.rows['agent-gateway-adapters'][0]['attributes']['functions'] = ['FNfixture2']  # GET shows the old one.
        versions = [c for c in self.tenant.writes() if c == ('POST', '/agent-gateway-adapters/ADfixture3')]
        result = self.run_deploy(edited)
        self.assertEqual(result['status'], 'needs-review')
        self.assertIn('does not show it', result['message'])
        self.assertEqual([c for c in self.tenant.writes() if c == ('POST', '/agent-gateway-adapters/ADfixture3')], versions)

    def test_lists_that_ignore_paging_are_read_once_without_duplicates(self):
        self.tenant.ignore_paging = True
        for index in range(150):
            self.tenant.rows['functions'].append({'id': f'FNother{index}', 'attributes': {
                'extension_point': 'route.request', 'sha256': 'f' * 64}})
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        reads = [c for c in self.tenant.calls if c[1].startswith('/functions?')]
        self.assertEqual(len(reads), 2)  # The second page brought nothing new.

    def test_no_binding_without_an_adapter_version(self):
        self.tenant.adapter_versions = False
        result = self.run_deploy()
        self.assertEqual(result['status'], 'needs-review')
        self.assertIn('version of adapter fixture-pay could not be read', result['message'])
        self.assertFalse(self.tenant.rows['agent-gateway-adapter-destinations'])
        self.assertNotIn(('POST', '/functions/FNfixture2/invocations'), self.tenant.writes())

    def test_enable_happens_only_after_readback(self):
        result = self.run_deploy(self.two_bindings(), enable=True)
        self.assertEqual(result['status'], 'deployed', result)
        writes = self.tenant.writes()
        creates = [i for i, call in enumerate(writes) if call == ('POST', '/agent-gateway-adapter-destinations')]
        enables = [i for i, call in enumerate(writes) if call[0] == 'PATCH']
        self.assertEqual((len(creates), len(enables)), (2, 2))
        self.assertLess(max(creates), min(enables))  # Created disabled, enabled afterwards.
        reads = [i for i, call in enumerate(self.tenant.calls) if call[0] == 'GET' and call[1].startswith('/agent-gateway-adapters/')]
        self.assertLess(reads[0], self.tenant.calls.index(writes[min(enables)]))
        self.assertEqual(set(self.binding_rows().values()), {True})
        self.assertIs(result['bindingsEnabled'], True)

    def test_a_failed_enable_turns_off_what_this_run_enabled(self):
        self.tenant.fail[('PATCH', '/agent-gateway-adapter-destinations/AXfixture6')] = ApiError(409, 'destination_overlap')
        result = self.run_deploy(self.two_bindings(), enable=True)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual((result['reverted'], result['stillEnabled']), (['AXfixture5'], []))
        self.assertIn('turned off again', result['message'])
        self.assertEqual(self.binding_rows(), {'AXfixture5': False, 'AXfixture6': False})
        self.assertIs(result['bindingsEnabled'], False)

    def test_a_revert_that_cannot_be_confirmed_is_reported(self):
        self.tenant.fail[('PATCH', '/agent-gateway-adapter-destinations/AXfixture5')] = [None, ApiError(500, 'x')]
        self.tenant.fail[('PATCH', '/agent-gateway-adapter-destinations/AXfixture6')] = ApiError(409, 'destination_overlap')
        result = self.run_deploy(self.two_bindings(), enable=True)
        self.assertEqual(result['stillEnabled'], ['AXfixture5'])
        self.assertIn('Turning off AXfixture5 could not be confirmed', result['message'])

    def test_a_binding_enabled_before_this_run_is_never_turned_off(self):
        self.run_deploy()
        self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']['enabled'] = True
        value = self.two_bindings()
        self.tenant.fail[('PATCH', '/agent-gateway-adapter-destinations/AXfixture6')] = ApiError(409, 'destination_overlap')
        result = self.run_deploy(value, enable=True)
        self.assertEqual(result['reverted'], [])
        self.assertIs(self.binding_rows()['AXfixture5'], True)

    def test_a_same_name_adapter_this_tool_did_not_create_is_never_touched(self):
        self.tenant.rows['agent-gateway-adapters'].append({'id': 'ADteammate', 'attributes': {
            'name': 'fixture-pay', 'functions': ['FNtheirs'], 'version': 4, 'owner': 'tenant'}})
        result = self.run_deploy()
        self.assertEqual((result['status'], result['nameConflict']), ('needs-review', 'fixture-pay'))
        self.assertIn('was not created by this tool. Draft again with another name', result['message'])
        self.assertEqual(self.tenant.writes(), [])  # Refused in the read-only preflight.
        self.assertEqual(self.tenant.rows['agent-gateway-adapters'][0]['attributes']['functions'], ['FNtheirs'])

    def test_an_adapter_this_tool_created_may_be_versioned(self):
        self.run_deploy()
        self.assertTrue(self.ledger.owns('tntFixture', 'ADfixture3'))
        self.assertTrue(Ledger(Path(self.temp.name) / 'ledger.json').owns('tntFixture', 'ADfixture3'))
        result = self.run_deploy(bundle(sources={'reveal.star': SOURCE + '# edited\n'}))
        self.assertEqual(result['adapter']['outcome'], 'versioned')

    def test_delete_everything_and_redeploy_sends_new_creates(self):
        self.run_deploy()
        self.tenant.delete_everything()  # The developer followed the rollback list.
        before = len(self.tenant.writes())
        result = self.run_deploy(ledger=Ledger())
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(len(self.tenant.writes()) - before, 5)  # destination, function, adapter, dry run, binding
        self.assertEqual(len(self.tenant.rows['agent-gateway-adapter-destinations']), 1)

    def test_enable_disable_enable_sends_the_second_enable(self):
        self.run_deploy(enable=True)
        self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']['enabled'] = False  # Turned off by hand.
        result = self.run_deploy(enable=True)
        self.assertEqual(result['status'], 'deployed', result)
        self.assertIs(self.binding_rows()['AXfixture5'], True)
        self.assertEqual([call for call in self.tenant.writes() if call[0] == 'PATCH'],
                         [('PATCH', '/agent-gateway-adapter-destinations/AXfixture5')] * 2)

    def test_a_fixed_rejection_is_sent_again(self):
        self.tenant.fail[('POST', '/agent-gateway-adapter-destinations')] = ApiError(409, 'destination_overlap')
        self.assertEqual(self.run_deploy()['status'], 'rejected')
        del self.tenant.fail[('POST', '/agent-gateway-adapter-destinations')]  # The developer fixed the overlap.
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(len(self.tenant.rows['agent-gateway-adapter-destinations']), 1)

    def test_an_unconfirmed_write_is_sent_again_only_with_the_opt_in(self):
        self.tenant.fail[('POST', '/functions')] = TimeoutError('synthetic')
        self.run_deploy()
        del self.tenant.fail[('POST', '/functions')]
        refused = self.run_deploy()
        self.assertEqual(refused['status'], 'unconfirmed')
        self.assertIn('not sent again automatically', refused['message'])
        result = self.run_deploy(retry_unconfirmed=True)
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(len(self.tenant.rows['functions']), 1)

    def test_creates_in_order_disabled_and_reads_back(self):
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed', result)
        order = [path.split('/')[1] for method, path in self.tenant.writes()]
        self.assertEqual(order, ['agent-gateway-destinations', 'functions', 'agent-gateway-adapters', 'functions',
                                 'agent-gateway-adapter-destinations'])
        self.assertEqual(self.tenant.writes()[3][1], '/functions/FNfixture2/invocations')
        binding = self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']
        # The bundle asked for an enabled binding; only the caller's enable flag can do that.
        self.assertIs(binding['enabled'], False)
        self.assertEqual(binding['adapter_version'], 1)
        self.assertEqual(binding['functions'], [{'id': 'FNfixture2', 'inputs': {'pan': 'card_number'}}])
        self.assertEqual(result['readback'], {'destinations': True, 'functions': True, 'adapter': True, 'bindings': True})
        self.assertEqual(result['session'], {'adapter': 'ADfixture3', 'allowed_hosts': ['shop.example', 'pay.example']})
        self.assertEqual([row['path'].split('/')[1] for row in result['rollback']],
                         ['agent-gateway-adapter-destinations', 'agent-gateway-adapters', 'functions', 'agent-gateway-destinations'])
        self.assertEqual((result['merchantRequestsSent'], result['paymentRetried']), (0, False))
        self.assertNotIn('return request', json.dumps(result))

    def test_second_run_reuses_everything_and_writes_nothing(self):
        first = self.run_deploy()
        writes = len(self.tenant.writes())
        second = self.run_deploy()
        self.assertEqual(second['status'], 'deployed')
        self.assertEqual(len(self.tenant.writes()), writes)
        self.assertEqual({row['outcome'] for key in ('destinations', 'functions', 'bindings') for row in second[key]}, {'reused'})
        self.assertEqual(second['adapter']['outcome'], 'reused')
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(second['rollback'], [])

    def test_existing_function_with_the_same_source_is_reused(self):
        self.tenant.rows['functions'].append({'id': 'FNexisting', 'attributes': {
            'name': 'other name', 'extension_point': 'route.request', 'sha256': SHA}})
        self.tenant.rows['agent-gateway-destinations'].append({'id': 'AGDexisting', 'attributes': {
            'host_pattern': 'pay.example', 'action': 'trust'}})
        result = self.run_deploy()
        self.assertEqual(result['status'], 'deployed')
        self.assertEqual(result['functions'][0]['id'], 'FNexisting')
        self.assertEqual(result['destinations'][0]['outcome'], 'reused')
        self.assertEqual(self.tenant.rows['agent-gateway-destinations'][0]['attributes']['action'], 'trust')
        self.assertNotIn(('POST', '/functions'), self.tenant.writes())
        self.assertNotIn(('POST', '/agent-gateway-destinations'), self.tenant.writes())

    def test_changed_source_adds_an_adapter_version_and_moves_the_binding(self):
        self.run_deploy()
        edited = bundle(sources={'reveal.star': SOURCE + '# edited\n'})
        result = self.run_deploy(edited)
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual((result['adapter']['outcome'], result['adapter']['version']), ('versioned', 2))
        self.assertEqual(result['bindings'][0]['outcome'], 'updated')
        self.assertEqual(self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']['adapter_version'], 2)
        self.assertEqual(result['rollback'][0]['attributes']['adapter_version'], 1)

    def test_blocking_destination_stops_before_any_write(self):
        self.tenant.rows['agent-gateway-destinations'].append({'id': 'AGDblock', 'attributes': {
            'host_pattern': '*.example', 'action': 'block'}})
        result = self.run_deploy()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.tenant.writes(), [])
        self.assertEqual(self.tenant.rows['agent-gateway-destinations'][0]['attributes']['action'], 'block')

    def test_unconfirmed_write_stops_and_a_retry_replays_the_journal(self):
        self.tenant.fail[('POST', '/functions')] = TimeoutError('synthetic timeout with secret detail')
        result = self.run_deploy()
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertEqual(result['step'], 'function reveal')
        self.assertNotIn('secret detail', json.dumps(result))
        self.assertFalse(self.tenant.rows['agent-gateway-adapters'])
        attempts = self.tenant.writes().count(('POST', '/functions'))
        # Running it again must not repeat the uncertain write.
        del self.tenant.fail[('POST', '/functions')]
        again = self.run_deploy()
        self.assertEqual(again['status'], 'unconfirmed')
        self.assertEqual(again['requestId'], result['requestId'])
        self.assertEqual(self.tenant.writes().count(('POST', '/functions')), attempts)

    def test_rejected_binding_is_reported_without_continuing(self):
        self.tenant.fail[('POST', '/agent-gateway-adapter-destinations')] = ApiError(409, 'destination_overlap secret body')
        result = self.run_deploy()
        self.assertEqual((result['status'], result['httpStatus']), ('rejected', 409))
        self.assertNotIn('secret body', json.dumps(result))
        self.assertEqual(result['readback'], {})
        # Created resources so far can be undone, newest first.
        self.assertEqual([row['path'].split('/')[1] for row in result['rollback']],
                         ['agent-gateway-adapters', 'functions', 'agent-gateway-destinations'])

    def test_failed_dry_run_stops_before_binding(self):
        self.tenant.invocation_status = 'failed'
        result = self.run_deploy()
        self.assertEqual(result['status'], 'dry-run-failed')
        self.assertEqual(result['dryRuns'][0]['invocationStatus'], 'failed')
        self.assertFalse(self.tenant.rows['agent-gateway-adapter-destinations'])

    def test_missing_passthrough_fixture_is_refused_before_any_write(self):
        with self.assertRaises(ValueError) as error:
            self.run_deploy(bundle(fixtures=[bundle()['fixtures'][1]]))  # Only the reveal fixture.
        self.assertIn('passthrough fixture', str(error.exception))
        self.assertEqual(self.tenant.calls, [])

    def test_todo_markers_in_the_sources_refuse_the_deploy(self):
        with self.assertRaises(ValueError) as error:
            self.run_deploy(bundle(sources={'reveal.star': SOURCE + '# TODO(adapter-draft): finish the encrypt step\n'}))
        self.assertIn('finish the encrypt step', str(error.exception))
        # For client-side encryption the markers in the files decide, not the list saved at drafting time.
        done = bundle(style='encrypt-capture', unresolved=[{'what': 'reveal.star:3: write the encrypt step'}])
        self.assertEqual(self.run_deploy(done)['status'], 'deployed')

    def test_dry_run_status_other_than_succeeded_is_reported_by_word(self):
        self.tenant.invocation_status = 'completed'
        result = self.run_deploy()
        self.assertEqual(result['status'], 'dry-run-failed')
        self.assertIn('returned status completed', result['message'])

    def test_rejected_binding_under_a_wildcard_destination_says_so(self):
        self.tenant.rows['agent-gateway-destinations'].append({'id': 'AGDwild', 'attributes': {
            'host_pattern': '*.example', 'action': 'guarded'}})
        self.tenant.fail[('POST', '/agent-gateway-adapter-destinations')] = ApiError(422, 'unknown_host')
        result = self.run_deploy()
        self.assertEqual((result['status'], result['httpStatus'], result['step']), ('rejected', 422, 'binding reveal-1-pay-example'))
        self.assertIn('wildcard destination *.example', result['message'])
        self.assertNotIn(('POST', '/agent-gateway-destinations'), self.tenant.writes())

    def test_a_bundle_from_the_real_draft_deploys(self):
        # Keeps adapter_draft and deploy from drifting apart: a synthetic reveal profile, drafted for real.
        import adapter_draft
        profile = {'version': 1, 'page': {'host': 'shop.example'}, 'frames': [], 'style': 'reveal',
                   'confidence': 'medium', 'evidence': [], 'provider': {}, 'limits': [],
                   'encryption': {'suspected': False, 'ciphertextFields': [], 'keySources': []},
                   'cardRequests': [{'entry': 3, 'requestId': 'fixture', 'host': 'api.pay.example', 'method': 'POST',
                                     'path': '/v2/payments', 'pathPattern': '/v2/payments',
                                     'contentType': 'application/json', 'frameOrigin': 'https://api.pay.example',
                                     'status': 200, 'refusal': None,
                                     'fields': [{'role': 'card_number', 'location': 'json', 'path': '$.card.number', 'form': 'exact'},
                                                {'role': 'card_cvc', 'location': 'json', 'path': '$.card.cvc', 'form': 'exact'}]}]}
        drafted = adapter_draft.draft(profile)
        self.assertEqual(drafted['unresolved'], [])
        result = self.run_deploy(drafted)
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(result['session']['allowed_hosts'], ['api.pay.example'])
        binding = self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']
        self.assertEqual(binding['when']['host'], 'api.pay.example')
        self.assertIs(binding['enabled'], False)
        self.assertTrue(result['dryRuns'] and all(row['invocationStatus'] == 'succeeded' for row in result['dryRuns']))

    def test_enable_flag_creates_enabled_bindings(self):
        result = self.run_deploy(enable=True)
        self.assertEqual(result['status'], 'deployed')
        self.assertIs(self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']['enabled'], True)
        self.assertIn('Bindings are enabled', result['message'])

    def test_default_swap_deploys_only_the_hosts(self):
        value = bundle(style='default-swap', sources={}, fixtures=[], spec=None,
                       operations=[{'step': 'destination', 'host': 'pay.example', 'action': 'guarded'}])
        result = self.run_deploy(value)
        self.assertEqual(result['status'], 'deployed', result)
        self.assertEqual(self.tenant.writes(), [('POST', '/agent-gateway-destinations')])
        self.assertEqual(result['session'], {'adapter': None, 'allowed_hosts': ['shop.example', 'pay.example']})
        self.assertEqual(result['readback'], {'destinations': True})
        self.assertEqual(result['rollback'], [{'method': 'DELETE', 'path': '/agent-gateway-destinations/AGDfixture1'}])
        with self.assertRaises(ValueError):
            self.run_deploy(bundle(operations=[{'step': 'binding', 'key': 'reveal', 'when': {'host': 'pay.example'}}]))

    def test_binding_must_name_its_function(self):
        value = bundle()
        del value['operations'][3]['function']  # The binding key is not a function key.
        # The whole plan is checked before the first write, so nothing is created.
        with self.assertRaises(ValueError) as error:
            self.run_deploy(value)
        self.assertIn('reveal-1-pay-example', str(error.exception))
        self.assertEqual(self.tenant.calls, [])

    def test_unresolved_routes_are_named_in_the_refusal(self):
        with self.assertRaises(ValueError) as error:
            self.run_deploy(bundle(unresolved=[{'what': 'POST pay.example /v2/vault could not be mapped', 'evidence': []}]))
        self.assertIn('/v2/vault could not be mapped', str(error.exception))
        self.assertEqual(self.tenant.calls, [])

    def test_overlap_rejection_names_the_condition(self):
        self.tenant.fail[('POST', '/agent-gateway-adapter-destinations')] = ApiError(409, 'destination_overlap')
        self.assertIn('destination_overlap', self.run_deploy()['message'])

    def test_refusals_happen_before_any_call(self):
        for environment in ('live', 'production'):
            with self.assertRaises(ValueError):
                deploy(self.bridge.execute, self.catalog, environment, bundle())
        for value in (bundle(unresolved=['encrypt function']), bundle(style='no-card-traffic'),
                      bundle(operations=[]), None):
            with self.assertRaises(ValueError):
                deploy(self.bridge.execute, self.catalog, 'sandbox', value)
        with self.assertRaises(ValueError):
            self.run_deploy(enable='yes')
        self.assertEqual(self.tenant.calls, [])

    def test_cancel_sends_no_further_write(self):
        import threading
        closing = threading.Event()
        closing.set()
        result = deploy(self.bridge.execute, self.catalog, 'sandbox', bundle(), cancel=closing)
        self.assertEqual((result['status'], result['message']), ('cancelled', 'Stopped because the helper is closing.'))
        self.assertEqual(self.tenant.writes(), [])

    def test_bridge_without_write_permission_stops_at_the_first_write(self):
        self.bridge.allow_writes = False
        result = self.run_deploy()
        self.assertEqual(result['status'], 'stopped')
        self.assertIn('--mcp-write', result['message'])
        self.assertEqual(self.tenant.writes(), [])

    def test_pagination_reads_every_page(self):
        for index in range(150):
            self.tenant.rows['functions'].append({'id': f'FNother{index}', 'attributes': {
                'extension_point': 'route.request', 'sha256': 'f' * 64}})
        self.tenant.rows['functions'].append({'id': 'FNlast', 'attributes': {'extension_point': 'route.request', 'sha256': SHA}})
        result = self.run_deploy()
        self.assertEqual(result['functions'][0]['id'], 'FNlast')
        self.assertIn(('GET', '/functions?limit=100&offset=100'), self.tenant.calls)


class AutomaticTests(unittest.TestCase):
    """AdapterWorkflow.automatic with stand-in profile, draft and session modules over the fake tenant."""
    def setUp(self):
        from adapter_deploy import AdapterWorkflow
        from session_operations import private_json
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.tenant = FakeTenant()
        self.session_file = root / 'sessions' / 'RSfixture.json'
        self.save_session({'allowed_hosts': ['shop.example']})
        self.catalog = SimpleNamespace(tenant='tntFixture', client=self.tenant, operations=Mock(),
                                       saved=lambda sid: root / 'sessions' / (sid + '.json'))
        self.registry = SimpleNamespace(get=lambda env: self.catalog)
        self.captures = root / 'captures'
        self.cid = 'CAP' + 'e' * 32
        self.log = {'_capture': {'stoppedAt': '2026-01-01T00:00:00Z', 'testUrl': 'https://shop.example/checkout',
                                 'testContext': {'sessionId': 'RSfixture', 'environment': 'sandbox'}}, 'entries': []}
        private_json(self.captures / (self.cid + '.har'), {'log': self.log})
        self.style, self.drafts, self.sessions = 'reveal', [], []
        drafts = {'reveal': bundle(),
                  'default-swap': bundle(style='default-swap', sources={}, fixtures=[],
                                         operations=[{'step': 'destination', 'host': 'pay.example', 'action': 'guarded'}]),
                  'encrypt-capture': bundle(style='encrypt-capture', sources={}, fixtures=[],
                                            operations=[{'step': 'destination', 'host': 'pay.example', 'action': 'guarded'}],
                                            unresolved=[{'what': 'Write an encrypt function for the provider.'}])}
        self.roles = ['card_number', 'card_cvc']  # Roles the profile's card requests show.
        self.seen_standins = []
        # An eligible profile by default: one host, sent from the card frame, nothing encrypted, confidence high.
        self.request_extra, self.profile_extra, self.more_requests = {'frameHasCardFields': True, 'frameIsMain': False}, {}, []

        def build_profile(log, standins):
            self.seen_standins.append(standins)
            requests = [{'host': 'pay.example', 'fields': [{'role': role} for role in self.roles], **self.request_extra}]
            return {'version': 1, 'style': self.style, 'confidence': 'high', 'cardRequests': requests + self.more_requests,
                    'encryption': {'suspected': False}, **self.profile_extra}
        profile_module = SimpleNamespace(build_profile=build_profile)

        def draft(profile, name=None):
            self.drafts.append(profile['style'])
            value = copy.deepcopy(drafts[profile['style']])
            if name:
                value['name'] = name
                for op in value['operations']:
                    if op['step'] == 'adapter':
                        op['name'] = name
            return value

        def fresh_session(catalog, session_id, *, adapter, allowed_hosts, kit_wrapper=None, fresh_test_card=None):
            self.sessions.append({'session': session_id, 'adapter': adapter, 'hosts': allowed_hosts})
            self.wrappers.append(kit_wrapper)
            self.storers.append(fresh_test_card)
            return {'status': self.session_status, 'sessionId': 'RSnew' if self.session_status == 'created' else None,
                    'allowedHosts': ['shop.example', *allowed_hosts], 'message': 'fixture message'}
        self.session_status, self.wrappers, self.storers = 'created', [], []

        def public_test_card_storer(catalog):
            if catalog is not self.catalog:
                raise AssertionError('storer built for another catalog')
            return 'fixture-storer'
        modules = patch.dict('sys.modules', {'checkout_profile': profile_module, 'adapter_draft': SimpleNamespace(draft=draft),
                                             'adapter_session': SimpleNamespace(fresh_session=fresh_session,
                                                                                public_test_card_storer=public_test_card_storer)})
        modules.start()
        self.addCleanup(modules.stop)
        self.workflow = AdapterWorkflow(self.registry, 'sandbox', self.captures, kit_wrapper='/fixture/kit/awg')

    def save_session(self, attributes, cvc=True, key='tokens'):
        # Saved creation responses keep the stand-ins in `tokens`; `session_aliases` is the older fallback.
        from session_operations import private_json
        aliases = [{'format': 'card_number', 'value': 'standin-number'}] + (
            [{'format': 'card_cvc', 'value': 'standin-cvc'}] if cvc else [])
        private_json(self.session_file, {'data': {'id': 'RSfixture', 'attributes': {key: aliases, **attributes}}})

    def live_log(self):
        live = copy.deepcopy(self.log)
        del live['_capture']['stoppedAt']
        return live

    def binding(self):
        return self.tenant.rows['agent-gateway-adapter-destinations'][0]['attributes']

    def test_reveal_is_deployed_enabled_and_a_fresh_session_created(self):
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted', result)
        self.assertEqual(result['adapter'], {'id': 'ADfixture3', 'name': 'fixture-pay'})
        self.assertIs(result['bindingsEnabled'], True)
        self.assertIs(self.binding()['enabled'], True)
        # Created disabled, enabled only after every check passed.
        self.assertIn(('PATCH', '/agent-gateway-adapter-destinations/AXfixture5'), self.tenant.writes())
        self.assertEqual(self.sessions, [{'session': 'RSfixture', 'adapter': 'ADfixture3', 'hosts': ['pay.example', 'shop.example']}])
        self.assertEqual(self.wrappers, ['/fixture/kit/awg'])
        self.assertEqual(result['session']['id'], 'RSnew')
        self.assertEqual(self.seen_standins[0], {'card_number': ['standin-number'], 'card_cvc': ['standin-cvc']})
        self.assertEqual((result['merchantRequestsSent'], result['paymentRetried']), (0, False))
        self.assertEqual(set(result), {'captureId', 'status', 'style', 'confidence', 'message', 'adapter', 'bindingsEnabled',
                                       'session', 'unresolved', 'merchantRequestsSent', 'paymentRetried', 'sessionCounts',
                                       'cardLikeHosts'})
        self.assertEqual(set(result), set(AUTOMATIC_RESULT))
        self.assertEqual(result['cardLikeHosts'], [])
        for secret in ('standin-number', 'standin-cvc', 'return request'):
            self.assertNotIn(secret, json.dumps(result))

    def test_second_call_is_unchanged_and_creates_nothing(self):
        first = self.workflow.automatic(self.cid)
        writes = len(self.tenant.writes())
        second = self.workflow.automatic(self.cid)
        self.assertEqual(second['status'], 'unchanged')
        self.assertEqual((second['adapter'], second['session']), (first['adapter'], first['session']))
        self.assertEqual(len(self.tenant.writes()), writes)
        self.assertEqual(len(self.sessions), 1)

    def test_session_that_already_runs_the_adapter_is_unchanged(self):
        self.save_session({'adapter': 'fixture-pay', 'allowed_hosts': ['shop.example', 'pay.example']})
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'unchanged')
        self.assertEqual(self.tenant.writes(), [])
        self.assertEqual(self.sessions, [])

    def test_encryption_needs_a_function_and_deploys_nothing(self):
        self.style = 'encrypt-capture'
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'needs-function')
        self.assertIn('adapter_draft', result['message'])
        self.assertEqual(result['unresolved'], ['Write an encrypt function for the provider.'])
        self.assertEqual(self.tenant.calls, [])
        self.assertTrue((self.captures / 'adapters' / self.cid / 'bundle.json').exists())

    def test_no_card_traffic_drafts_and_deploys_nothing(self):
        self.style = 'no-card-traffic'
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'no-card-traffic')
        self.assertEqual((self.drafts, self.tenant.calls, self.sessions), ([], [], []))
        # A profile without cardLikeWithoutStandin (an older checkout_profile) keeps the plain message.
        self.assertEqual(result['cardLikeHosts'], [])
        self.assertIn('No request carried the session\'s stand-ins yet', result['message'])

    def test_no_card_traffic_names_the_hosts_that_received_another_card_number(self):
        self.style = 'no-card-traffic'
        entry = {'method': 'POST', 'path': '/v1/pay', 'frameCardRelation': 'self', 'entry': 3}
        self.profile_extra = {'cardLikeWithoutStandin': [
            {**entry, 'host': 'pay.example'}, {**entry, 'host': 'api.psp.example'}, {**entry, 'host': 'pay.example'}]}
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'no-card-traffic')  # Retryable: the next recording decides again.
        self.assertEqual(result['cardLikeHosts'], ['api.psp.example', 'pay.example'])
        message = result['message']
        self.assertIn('A card-like number was sent to api.psp.example, pay.example', message)
        self.assertIn('not this session\'s stand-in', message)
        self.assertIn('for session RSfixture', message)
        self.assertIn('not a real card number', message)
        self.assertTrue(message.endswith('Nothing was deployed.'))
        # Nothing else changes: no draft, no gateway call, no session, nothing saved for the recording.
        self.assertEqual((self.drafts, self.tenant.calls, self.sessions), ([], [], []))
        self.assertFalse((self.captures / 'adapters' / self.cid).exists())
        # Only hosts: no path, method or other entry detail reaches the result.
        self.assertNotIn('/v1/pay', json.dumps(result))
        # A live snapshot says the same.
        self.assertEqual(self.workflow.automatic(self.cid, log=self.live_log())['cardLikeHosts'],
                         ['api.psp.example', 'pay.example'])

    def test_card_like_hosts_are_capped_sorted_and_tolerate_bad_entries(self):
        self.style = 'no-card-traffic'
        hosts = [f'h{n}.example' for n in (7, 3, 9, 1, 5, 2, 8)]
        self.profile_extra = {'cardLikeWithoutStandin': [{'host': host} for host in hosts] + [
            'not a dict', {'host': None}, {'host': 'bad host/with path'}, {}]}
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['cardLikeHosts'], ['h1.example', 'h2.example', 'h3.example', 'h5.example', 'h7.example'])
        for host in result['cardLikeHosts']:
            self.assertIn(host, result['message'])
        self.assertNotIn('h8.example', result['message'])
        self.assertEqual(card_like_hosts({'cardLikeWithoutStandin': 'not a list'}), [])
        self.assertEqual(card_like_hosts({}), [])
        self.assertEqual(card_like_hosts(None), [])
        # Card traffic: the key does not change the path (the profile's style decides), and the result is empty.
        self.style = 'reveal'
        self.assertEqual(self.workflow.automatic(self.cid)['cardLikeHosts'], [])

    def test_default_swap_adds_hosts_and_a_session_without_an_adapter(self):
        self.style = 'default-swap'
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted', result)
        self.assertIsNone(result['adapter'])
        self.assertEqual(self.tenant.writes(), [('POST', '/agent-gateway-destinations')])
        self.assertEqual(self.sessions[0]['adapter'], '')

    def test_unconfirmed_write_stops_before_enabling_or_a_session(self):
        self.tenant.fail[('POST', '/functions')] = TimeoutError('synthetic')
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertIn('Stopped before enabling anything', result['message'])
        self.assertFalse(self.tenant.rows['agent-gateway-adapter-destinations'])
        self.assertEqual(self.sessions, [])

    def test_failed_dry_run_or_block_is_a_terminal_deploy_stop(self):
        self.tenant.invocation_status = 'failed'
        result = self.workflow.automatic(self.cid)
        # Distinct from 'failed' (nothing attempted), so the recorder does not retry it on every new request.
        self.assertEqual(result['status'], 'deploy-stopped')
        self.assertIn('dry run', result['message'])
        self.assertFalse(self.tenant.rows['agent-gateway-adapter-destinations'])
        self.tenant = FakeTenant()
        self.catalog.client = self.tenant
        self.tenant.rows['agent-gateway-destinations'].append({'id': 'AGDblock', 'attributes': {'host_pattern': 'pay.example', 'action': 'block'}})
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'deploy-stopped')
        self.assertIn('blocks pay.example', result['message'])
        self.assertEqual(self.tenant.writes(), [])

    def test_tokens_are_the_stand_in_source_and_session_aliases_the_fallback(self):
        self.workflow.automatic(self.cid)
        self.assertEqual(self.seen_standins[-1], {'card_number': ['standin-number'], 'card_cvc': ['standin-cvc']})
        self.save_session({'allowed_hosts': ['shop.example']}, key='session_aliases')
        self.workflow.profile(self.cid)
        self.assertEqual(self.seen_standins[-1], {'card_number': ['standin-number'], 'card_cvc': ['standin-cvc']})
        self.save_session({'allowed_hosts': ['shop.example']}, key='unrelated')
        self.workflow.profile(self.cid)
        self.assertEqual(self.seen_standins[-1], {'card_number': [], 'card_cvc': []})

    def assert_needs_review(self, fragment):
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'needs-review', result)
        self.assertIn(fragment, result['message'])
        self.assertIn('adapter_deploy', result['message'])
        self.assertEqual((self.tenant.calls, self.sessions), ([], []))
        self.assertIn(fragment, self.workflow.draft(self.cid)['warnings'][0])

    def test_low_confidence_needs_review(self):
        self.profile_extra = {'confidence': 'low'}
        self.assert_needs_review('confidence is low')

    def test_more_than_one_card_host_needs_review(self):
        self.more_requests = [{'host': 'telemetry.example', 'fields': [{'role': 'card_number'}], 'frameHasCardFields': True}]
        self.assert_needs_review('Card requests go to 2 hosts (pay.example, telemetry.example)')

    def test_suspected_encryption_next_to_plaintext_needs_review(self):
        self.profile_extra = {'encryption': {'suspected': True}}
        self.assert_needs_review('Encrypted-looking fields')

    def test_card_request_from_a_frame_without_card_fields_needs_review(self):
        self.request_extra = {'frameHasCardFields': False}
        self.assert_needs_review('frame unrelated to the card fields')

    def test_unknown_sending_frame_waits_live_and_needs_review_when_finished(self):
        for extra in ({'frameHasCardFields': None}, {}):  # A missing key counts as unknown.
            self.request_extra = extra
            live = self.workflow.automatic(self.cid, log=self.live_log())
            self.assertEqual(live['status'], 'waiting')
            self.assertIn('Which frame sent the card', live['message'])
            self.assert_needs_review('Which frame sent a card request is not known')

    def test_eligible_draft_has_no_warnings(self):
        self.assertEqual(self.workflow.draft(self.cid)['warnings'], [])

    def test_cancel_before_enabling_leaves_bindings_disabled_and_creates_no_session(self):
        first = self.workflow.run_deploy

        def deploy_then_close(bundle, enable, **options):
            outcome = first(bundle, enable, **options)
            self.workflow.cancel()  # The helper closes while the first, disabled pass completes.
            return outcome
        self.workflow.run_deploy = deploy_then_close
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'deploy-stopped')
        self.assertIn('Stopped because the helper is closing', result['message'])
        self.assertIs(self.binding()['enabled'], False)
        self.assertNotIn('PATCH', [method for method, _ in self.tenant.writes()])
        self.assertEqual(self.sessions, [])

    def test_cancel_before_anything_is_a_plain_failure_with_no_calls(self):
        self.workflow.cancel()
        result = self.workflow.automatic(self.cid)
        self.assertEqual((result['status'], result['message']), ('failed', 'Stopped because the helper is closing.'))
        self.assertEqual(self.tenant.calls, [])

    def test_profile_and_draft_report_busy_instead_of_blocking(self):
        self.workflow.lock.acquire()  # An automatic run holds the workflow.
        try:
            with patch('adapter_deploy.BUSY_WAIT', 0.05):
                for method in (self.workflow.profile, self.workflow.draft):
                    with self.assertRaises(ValueError) as error:
                        method(self.cid)
                    self.assertIn('Another adaptation is running', str(error.exception))
        finally:
            self.workflow.lock.release()
        self.assertEqual(self.workflow.profile(self.cid)['captureId'], self.cid)

    def test_session_creation_failure_is_reported_after_deploying(self):
        self.session_status = 'failed'
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'deployed-no-session')
        self.assertEqual(result['message'], 'Adapter fixture-pay (ADfixture3) deployed; create a session with adapter '
                                            'ADfixture3 and hosts pay.example, shop.example.')
        self.assertEqual(result['session'], {'id': None, 'allowedHosts': ['pay.example', 'shop.example']})
        self.assertEqual(result['adapter'], {'id': 'ADfixture3', 'name': 'fixture-pay'})
        self.assertIs(result['bindingsEnabled'], True)
        # A repeat on the same evidence retries only the session step: it reads that the adapter still exists, no write.
        calls = len(self.tenant.writes())
        self.session_status = 'unknown'
        result = self.workflow.automatic(self.cid)
        self.assertEqual((result['status'], result['session']['id']), ('unconfirmed', None))
        self.assertIn('refresh the session list', result['message'])
        self.session_status = 'created'
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted')
        self.assertIn('if it is listed as available', result['message'])
        self.assertEqual(len(self.tenant.writes()), calls)
        self.assertNotIn(('POST', '/functions'), self.tenant.calls[-10:])
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'unchanged')
        self.assertEqual(len(self.sessions), 3)

    def test_live_snapshot_waits_for_both_card_roles(self):
        self.roles = ['card_number']  # The number went out first; the security code is sent separately.
        result = self.workflow.automatic(self.cid, log=self.live_log())
        self.assertEqual((result['status'], result['message']),
                         ('waiting', 'Card number seen; waiting for the security code before adapting.'))
        self.roles = ['card_cvc']
        self.assertEqual(self.workflow.automatic(self.cid, log=self.live_log())['message'],
                         'Security code seen; waiting for the card number before adapting.')
        self.assertEqual((self.drafts, self.tenant.calls, self.sessions), ([], [], []))
        self.assertFalse((self.captures / 'adapters' / 'index.json').exists())
        self.roles = ['card_number', 'card_cvc']
        self.assertEqual(self.workflow.automatic(self.cid, log=self.live_log())['status'], 'adapted')

    def test_session_without_a_cvc_stand_in_does_not_wait_forever(self):
        self.save_session({'allowed_hosts': ['shop.example']}, cvc=False)
        self.roles = ['card_number']
        self.assertEqual(self.workflow.automatic(self.cid, log=self.live_log())['status'], 'adapted')

    def test_encryption_is_decided_on_the_finished_recording(self):
        self.style = 'encrypt-capture'
        live = self.workflow.automatic(self.cid, log=self.live_log())
        self.assertEqual(live['status'], 'waiting')
        self.assertEqual(self.drafts, [])
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'needs-function')

    def test_in_memory_log_of_a_recording_in_progress(self):
        (self.captures / (self.cid + '.har')).unlink()
        live = self.live_log()
        result = self.workflow.automatic(self.cid, log=live)
        self.assertEqual(result['status'], 'adapted', result)
        saved = json.loads((self.captures / 'adapters' / self.cid / 'profile.json').read_text())
        self.assertIs(saved['inProgress'], True)
        # Without the snapshot, an unfinished recording on disk is refused.
        from session_operations import private_json
        private_json(self.captures / (self.cid + '.har'), {'log': live})
        with self.assertRaises(ValueError):
            self.workflow.profile(self.cid)

    def test_missing_session_context_is_a_safe_failure(self):
        from session_operations import private_json
        private_json(self.captures / (self.cid + '.har'), {'log': {'_capture': {'stoppedAt': 'x'}, 'entries': []}})
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('no session context', result['message'])
        self.session_file.unlink()
        private_json(self.captures / (self.cid + '.har'), {'log': self.log})
        self.assertIn('not saved on this machine', self.workflow.automatic(self.cid)['message'])

    def test_automatic_drafts_once_more_under_a_distinct_name(self):
        self.tenant.rows['agent-gateway-adapters'].append({'id': 'ADteammate', 'attributes': {
            'name': 'fixture-pay', 'functions': ['FNtheirs'], 'version': 4, 'owner': 'tenant'}})
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted', result)
        self.assertRegex(result['adapter']['name'], r'^fixture-pay-[0-9a-f]{6}$')
        self.assertNotEqual(result['adapter']['id'], 'ADteammate')
        self.assertEqual(self.tenant.rows['agent-gateway-adapters'][0]['attributes']['functions'], ['FNtheirs'])
        self.assertFalse(any(row['attributes']['adapter'] == 'ADteammate'
                             for row in self.tenant.rows['agent-gateway-adapter-destinations']))
        # The same evidence later (drafted under the original name again) is recognised, not deployed twice.
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'unchanged')
        self.assertEqual(len(self.sessions), 1)

    def test_local_edits_are_kept_and_shown_not_overwritten(self):
        drafted = self.workflow.draft(self.cid)
        self.assertEqual((drafted['edited'], drafted['unfinished']), (False, []))
        bundle_file = self.captures / 'adapters' / self.cid / 'bundle.json'
        stored = json.loads(bundle_file.read_text())
        stored['fixtures'].append({'name': 'agent-added', 'expect': 'passthrough', 'function': 'reveal',
                                   'request': {'method': 'GET', 'url': 'https://pay.example/x', 'headers': {}, 'body': ''}})
        bundle_file.write_text(json.dumps(stored))
        again = self.workflow.draft(self.cid)
        self.assertIs(again['edited'], True)
        self.assertEqual(again['bundle']['fixtures'][-1]['name'], 'agent-added')
        self.assertNotEqual(again['bundleSha256'], drafted['bundleSha256'])
        self.assertIn('agent-added', bundle_file.read_text())
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'needs-review')
        self.assertIn('local edits', result['message'])
        self.assertEqual(self.tenant.calls, [])

    def test_deploy_refuses_a_draft_that_changed_after_it_was_shown(self):
        shown = self.workflow.draft(self.cid)['bundleSha256']
        source = self.captures / 'adapters' / self.cid / 'sources' / 'reveal.star'
        source.write_text(SOURCE + '# changed after review\n')
        with self.assertRaises(ValueError) as error:
            self.workflow.deploy(self.cid, expected=shown)
        self.assertIn('The draft changed after it was shown', str(error.exception))
        self.assertEqual(self.tenant.calls, [])
        current = self.workflow.draft(self.cid)['bundleSha256']
        self.assertEqual(self.workflow.deploy(self.cid, expected=current)['status'], 'deployed')

    def test_a_deleted_adapter_is_deployed_again(self):
        first = self.workflow.automatic(self.cid)
        self.tenant.rows['agent-gateway-adapters'] = []
        again = self.workflow.automatic(self.cid)
        self.assertEqual(again['status'], 'adapted', again)
        self.assertNotEqual(again['adapter']['id'], first['adapter']['id'])
        self.assertEqual(len(self.sessions), 2)

    def test_a_new_recording_of_the_same_checkout_gets_only_a_fresh_session(self):
        from session_operations import private_json
        self.workflow.automatic(self.cid)
        writes = len(self.tenant.writes())
        other = 'CAP' + 'f' * 32
        private_json(self.captures / (other + '.har'), {'log': self.log})
        result = self.workflow.automatic(other)
        self.assertEqual(result['status'], 'adapted', result)
        self.assertEqual(len(self.tenant.writes()), writes)
        self.assertEqual(len(self.sessions), 2)
        # The recording that was adapted stays unchanged.
        self.assertEqual(self.workflow.automatic(other)['status'], 'unchanged')

    def test_follow_mode_stream_on_one_browser_run(self):
        from session_operations import private_json
        # A recording without card traffic leaves nothing on disk.
        self.style = 'no-card-traffic'
        quiet = 'CAP' + '2' * 32
        private_json(self.captures / (quiet + '.har'), {'log': self.log})
        self.assertEqual(self.workflow.automatic(quiet, log=self.live_log())['status'], 'no-card-traffic')
        self.assertEqual(self.workflow.automatic(quiet)['status'], 'no-card-traffic')
        self.assertFalse((self.captures / 'adapters' / quiet).exists())
        # The checkout is adapted once, on its own evidence.
        self.style = 'reveal'
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'adapted')
        writes = len(self.tenant.writes())
        # The developer reloads through the fresh session; its saved file need not echo the adapter.
        fresh = self.captures.parent / 'sessions' / 'RSnew.json'
        private_json(fresh, {'data': {'id': 'RSnew', 'attributes': {
            'tokens': [{'format': 'card_number', 'value': 'standin-new'}, {'format': 'card_cvc', 'value': 'standin-new-cvc'}],
            'allowed_hosts': ['shop.example']}}})
        again = 'CAP' + '3' * 32
        log = copy.deepcopy(self.log)
        log['_capture']['testContext']['sessionId'] = 'RSnew'
        private_json(self.captures / (again + '.har'), {'log': log})
        result = self.workflow.automatic(again)
        self.assertEqual(result['status'], 'unchanged', result)
        self.assertEqual(len(self.sessions), 1)  # No second session for the same checkout.
        self.assertEqual(len(self.tenant.writes()), writes)

    def test_card_requests_from_frames_related_to_the_card_fields_are_eligible(self):
        for relation in ('self', 'same-origin', 'ancestor'):
            self.request_extra = {'frameCardRelation': relation, 'knownTracker': False}
            self.assertEqual(review_reasons(self.build_profile()), [], relation)
        self.request_extra = {'frameCardRelation': 'ancestor', 'knownTracker': False}
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'adapted')

    def test_an_unrelated_frame_needs_review(self):
        self.request_extra = {'frameCardRelation': 'none', 'knownTracker': False}
        self.assert_needs_review('frame unrelated to the card fields')

    def test_an_unknown_frame_relation_waits_live_and_needs_review_when_finished(self):
        self.request_extra = {'frameCardRelation': None, 'knownTracker': False}
        self.assertEqual(self.workflow.automatic(self.cid, log=self.live_log())['status'], 'waiting')
        self.assert_needs_review('Which frame sent a card request is not known')

    def test_a_known_tracker_host_needs_review_and_is_named(self):
        self.request_extra = {'frameCardRelation': 'self', 'knownTracker': True}
        self.assert_needs_review('known replay, analytics or error-tracking host (pay.example)')

    def test_panel_made_sessions_get_the_public_test_card_storer(self):
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted')
        self.assertEqual(self.storers, ['fixture-storer'])
        self.assertIn('lasts only a few minutes', result['message'])
        # A storer the caller supplied is used as it is.
        from adapter_deploy import AdapterWorkflow
        other = 'CAP' + '1' * 32
        from session_operations import private_json
        private_json(self.captures / (other + '.har'), {'log': self.log})
        AdapterWorkflow(self.registry, 'sandbox', self.captures, fresh_test_card='caller-storer').automatic(other)
        self.assertEqual(self.storers[-1], 'caller-storer')

    def build_profile(self):
        return sys.modules['checkout_profile'].build_profile(self.log, {'card_number': ['x'], 'card_cvc': ['y']})

    def test_pause_before_the_call_attempts_nothing(self):
        import threading
        from adapter_deploy import PAUSED
        pause = threading.Event()
        pause.set()
        result = self.workflow.automatic(self.cid, cancel=pause)
        self.assertEqual((result['status'], result['message']), ('failed', PAUSED))
        self.assertEqual((self.tenant.calls, self.sessions), ([], []))
        self.assertFalse(self.workflow.cancelled.is_set())  # Pause never touches the shutdown Event.
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'adapted')  # A later check runs normally.

    def test_pause_before_a_gateway_write_stops_the_deploy(self):
        import threading
        from adapter_deploy import PAUSED
        pause = threading.Event()

        def pause_after_this_write():
            pause.set()  # The developer pauses while the function create is in flight; it completes.
            return None
        self.tenant.fail[('POST', '/functions')] = [pause_after_this_write]
        result = self.workflow.automatic(self.cid, cancel=pause)
        self.assertEqual(result['status'], 'deploy-stopped')
        self.assertIn(PAUSED, result['message'])
        self.assertEqual([path.split('/')[1] for _, path in self.tenant.writes()], ['agent-gateway-destinations', 'functions'])
        self.assertEqual(self.sessions, [])

    def test_pause_between_passes_leaves_bindings_disabled(self):
        import threading
        from adapter_deploy import PAUSED
        pause = threading.Event()
        first = self.workflow.run_deploy

        def deploy_then_pause(bundle, enable, **options):
            outcome = first(bundle, enable, **options)
            pause.set()
            return outcome
        self.workflow.run_deploy = deploy_then_pause
        result = self.workflow.automatic(self.cid, cancel=pause)
        self.assertEqual(result['status'], 'deploy-stopped')
        self.assertEqual(result['message'], PAUSED + ' Bindings were left disabled.')
        self.assertIs(self.binding()['enabled'], False)
        self.assertEqual(self.sessions, [])
        self.assertFalse(self.workflow.cancelled.is_set())

    def test_pause_before_the_session_step_creates_no_session(self):
        import threading
        from adapter_deploy import PAUSED
        pause = threading.Event()
        first = self.workflow.run_deploy

        def deploy_then_pause_after_enabling(bundle, enable, **options):
            outcome = first(bundle, enable, **options)
            if enable:
                pause.set()
            return outcome
        self.workflow.run_deploy = deploy_then_pause_after_enabling
        result = self.workflow.automatic(self.cid, cancel=pause)
        self.assertEqual((result['status'], result['message']), ('deploy-stopped', PAUSED + ' No session was created.'))
        self.assertEqual(self.sessions, [])
        # The deployment is remembered, so resuming later creates only the session.
        writes = len(self.tenant.writes())
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'adapted')
        self.assertEqual(len(self.tenant.writes()), writes)

    def test_shutdown_message_wins_over_pause(self):
        import threading
        from adapter_deploy import CLOSING
        pause = threading.Event()
        pause.set()
        self.workflow.cancel()
        self.assertEqual(self.workflow.automatic(self.cid, cancel=pause)['message'], CLOSING)

    def test_a_live_snapshot_is_identified_without_serializing_its_bodies(self):
        class Body:  # Fails loudly if anything serializes it (json.dumps(default=str) would call __str__).
            def __str__(self):
                raise AssertionError('a live body was serialized')
            __repr__ = __str__
        live = self.live_log()
        live['entries'] = [{'_requestId': 'REQ1', 'startedDateTime': '2026-01-01T00:00:01Z',
                            'request': {'postData': {'text': Body()}}, 'response': {'content': {'text': Body()}}},
                           {'_requestId': 'REQ2', 'startedDateTime': '2026-01-01T00:00:02Z',
                            'request': {'postData': {'text': Body()}}}]
        result = self.workflow.automatic(self.cid, log=live)
        self.assertEqual(result['status'], 'adapted', result)
        saved = json.loads((self.captures / 'adapters' / self.cid / 'profile.json').read_text())
        self.assertEqual(saved['digestKind'], 'snapshot')
        self.assertTrue(saved['harSha256'].startswith('snapshot:'))
        from adapter_deploy import snapshot_digest
        self.assertNotEqual(snapshot_digest(self.cid, live), snapshot_digest(self.cid, {**live, 'entries': live['entries'][:1]}))
        self.assertEqual(self.workflow.profile(self.cid)['digestKind'], 'file')

    def with_match(self, value):
        """Stand in for adapter_match with a fixed answer for this test."""
        calls = []

        def existing_adapter(card_requests, bindings, adapters):
            calls.append((card_requests, bindings, adapters))
            return value
        modules = patch.dict('sys.modules', {'adapter_match': SimpleNamespace(existing_adapter=existing_adapter)})
        modules.start()
        self.addCleanup(modules.stop)
        return calls

    def test_an_existing_adapter_the_session_already_runs_is_unchanged(self):
        self.with_match({'adapterId': 'ADexisting', 'adapterName': 'psp-reveal', 'owner': 'vgs', 'bindingIds': ['AXold']})
        self.save_session({'allowed_hosts': ['shop.example'], 'adapter': 'ADexisting'})
        self.tenant.reveal_sessions['RSfixture'] = {'reveal_count': 2, 'refusal_count': 0, 'state': 'active'}
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'unchanged', result)
        self.assertEqual(result['adapter'], {'id': 'ADexisting', 'name': 'psp-reveal', 'existing': True})
        self.assertTrue(result['message'].startswith('This checkout already has an adapter (psp-reveal); nothing to do.'))
        self.assertEqual(result['sessionCounts'], {'reveals': 2, 'refusals': 0})
        self.assertIn('VGS revealed the card on 2 request(s) in this session', result['message'])
        self.assertEqual((self.tenant.writes(), self.sessions), ([], []))

    def test_an_existing_adapter_is_used_in_a_fresh_session_without_deploying(self):
        calls = self.with_match({'adapterId': 'ADexisting', 'adapterName': 'psp-reveal', 'owner': 'tenant',
                                 'bindingIds': ['AXold']})
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'adapted', result)
        self.assertEqual(result['adapter'], {'id': 'ADexisting', 'name': 'psp-reveal', 'existing': True})
        self.assertIn('Used the existing adapter psp-reveal (nothing was deployed)', result['message'])
        self.assertEqual(self.tenant.writes(), [])  # Read-only: the tenant is not changed.
        self.assertEqual(self.sessions, [{'session': 'RSfixture', 'adapter': 'ADexisting', 'hosts': ['pay.example']}])
        # The matcher saw the profile's card requests and the tenant's bindings and adapters.
        self.assertEqual(calls[0][0][0]['host'], 'pay.example')
        self.assertEqual(calls[0][1:], ([], []))

    def test_more_than_one_covering_adapter_needs_review(self):
        self.with_match('ambiguous')
        self.tenant.rows['agent-gateway-adapters'] += [{'id': 'ADone', 'attributes': {'name': 'one'}},
                                                       {'id': 'ADtwo', 'attributes': {'name': 'two'}}]
        self.tenant.rows['agent-gateway-adapter-destinations'] += [
            {'id': 'AX1', 'attributes': {'adapter': 'ADone', 'enabled': True, 'when': {'host': 'pay.example'}}},
            {'id': 'AX2', 'attributes': {'adapter': 'ADtwo', 'enabled': True, 'when': {'host': 'pay.example'}}}]
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['status'], 'needs-review')
        self.assertIn('More than one adapter in this tenant already covers this checkout (one, two)', result['message'])
        self.assertEqual((self.tenant.writes(), self.sessions), ([], []))

    def test_no_existing_adapter_takes_the_usual_path(self):
        self.with_match(None)
        self.assertEqual(self.workflow.automatic(self.cid)['status'], 'adapted')
        self.assertIn(('POST', '/functions'), self.tenant.writes())

    def test_session_counts_are_added_only_when_vgs_reports_them(self):
        self.with_match(None)
        self.workflow.automatic(self.cid)  # Adapted: fresh session RSnew.
        # No readable counts: the result is unchanged and carries none.
        result = self.workflow.automatic(self.cid)
        self.assertEqual((result['status'], result['sessionCounts']), ('unchanged', None))
        self.assertNotIn('VGS revealed', result['message'])
        self.tenant.reveal_sessions['RSnew'] = {'reveal_count': 0, 'refusal_count': 1}
        result = self.workflow.automatic(self.cid)
        self.assertEqual(result['sessionCounts'], {'reveals': 0, 'refusals': 1})
        self.assertIn('has not revealed the card in this session yet; new bindings can take up to two minutes', result['message'])

    def test_live_is_refused(self):
        from adapter_deploy import AdapterWorkflow
        for method, args in (('automatic', ()), ('deploy', ())):
            with self.assertRaises(ValueError):
                getattr(AdapterWorkflow(self.registry, 'live', self.captures), method)(self.cid, *args)
        self.assertEqual(self.tenant.calls, [])


if __name__ == '__main__':
    unittest.main()
