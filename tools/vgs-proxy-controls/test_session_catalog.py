"""Read-only catalog/security checks with synthetic DEV-shaped fixtures."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import session_catalog as module


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.kit = Path(self.root.name)
        self.patch = patch.object(module, 'KIT', self.kit)
        self.patch.start()
        self.saved = self.kit / '.state-dev/sessions/RSFIRST.json'
        self.saved.parent.mkdir(parents=True)
        self.attributes = {'state': 'active', 'expires_at': '2099-01-01T00:00:00Z', 'allowed_hosts': ['checkout.invalid'],
                           'proxy': {'url': 'https://fixture:dummy@tntFixture.sandbox.verygoodproxy.io:3443',
                                     'pac_url': 'https://sandbox.vgsapi.io/reveal-sessions/RSFIRST.pac?signature=private-fixture',
                                     'ca_bundle': 'fixture-ca'}}
        self.saved.write_text(json.dumps({'data': {'id': 'RSFIRST', 'attributes': self.attributes}}))
        self.calls = []
        outer = self
        class Client:
            def api(self, method, path):
                outer.calls.append((method, path))
                if '?state=' in path:
                    return {'data': [{'id': sid, 'attributes': outer.attributes} for sid in ['RSFIRST', 'RSMISSING']],
                            'meta': {'total_elements': 2}}
                return {'data': {'id': 'RSFIRST', 'attributes': outer.attributes}}
        self.catalog = module.Catalog(self.saved, Client())

    def tearDown(self):
        self.patch.stop()
        self.root.cleanup()

    def test_public_list_and_private_config(self):
        listed = self.catalog.listing()
        self.assertTrue(listed['sessions'][0]['available'])
        self.assertFalse(listed['sessions'][1]['available'])
        self.assertNotIn('dummy', json.dumps(listed))
        self.assertNotIn('signature', json.dumps(listed))
        configured = self.catalog.configuration('RSFIRST')
        self.assertEqual(configured['sessionId'], 'RSFIRST')
        self.assertNotIn('?', configured['pacSource'])
        self.assertEqual({method for method, _ in self.calls}, {'GET'})

    def test_expired_revoked_and_incompatible(self):
        for state in ['expired', 'revoked']:
            self.attributes['state'] = state
            with self.assertRaises(ValueError): self.catalog.configuration('RSFIRST')
        self.attributes['state'] = 'active'
        self.attributes['expires_at'] = '2000-01-01T00:00:00Z'
        with self.assertRaises(ValueError): self.catalog.configuration('RSFIRST')
        with self.assertRaises(ValueError): module.session_config(self.saved, 'other-ca')

    def test_different_ca_uses_existing_local_trust_and_rechecks_selection(self):
        self.catalog.ca = 'original-launch-ca'
        with patch.object(module, 'ca_trusted_locally', return_value=False) as trust:
            listed = self.catalog.listing()['sessions'][0]
            self.assertFalse(listed['available'])
            self.assertIn('trust it locally', listed['reason'])
            with self.assertRaises(ValueError): self.catalog.configuration('RSFIRST')
        with patch.object(module, 'ca_trusted_locally', return_value=True):
            self.assertTrue(self.catalog.listing()['sessions'][0]['available'])
            self.assertEqual(self.catalog.configuration('RSFIRST')['sessionId'], 'RSFIRST')
            with self.assertRaises(ValueError): module.session_config(self.saved, 'original-launch-ca', 'live')
        with patch.object(module, 'ca_trusted_locally', return_value=False):
            with self.assertRaises(ValueError): self.catalog.configuration('RSFIRST')

    def test_loopback_requires_secret_and_rejects_web_origins(self):
        server = module.CatalogServer(None, catalog=self.catalog)
        try:
            url = server.config['url'] + '/sessions'
            for headers in [{}, {'Authorization': 'Bearer wrong'},
                            {'Authorization': 'Bearer ' + server.config['token'], 'Origin': 'https://merchant.invalid'}]:
                with self.assertRaises(HTTPError) as error: urlopen(Request(url, headers=headers))
                self.assertEqual(error.exception.code, 403)
            with urlopen(Request(url, headers={'Authorization': 'Bearer ' + server.config['token']})) as response:
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertEqual(len(json.load(response)['sessions']), 2)
        finally: server.close()

    def test_collect_token_endpoint_is_authenticated_post_only_no_store(self):
        self.catalog.operations.collect_token = Mock(return_value={'accessToken':'fixture-transient','tenantId':'fixture','environment':'dev'})
        server = module.CatalogServer(None,catalog=self.catalog)
        try:
            url=server.config['url']+'/environments/dev/collect-token'
            headers={'Authorization':'Bearer '+server.config['token'],'Content-Type':'application/json'}
            for extra in [{'Authorization':'Bearer wrong'},{'Origin':'https://merchant.invalid'}]:
                with self.assertRaises(HTTPError) as error: urlopen(Request(url,data=b'{"tenantId":"fixture","method":"aliases"}',headers={**headers,**extra}))
                self.assertEqual(error.exception.code,403)
            self.catalog.operations.collect_token.assert_not_called()
            with self.assertRaises(HTTPError): urlopen(Request(url,headers=headers))
            with urlopen(Request(url,data=b'{"tenantId":"fixture","method":"aliases"}',headers=headers)) as response:
                self.assertEqual(response.headers['Cache-Control'],'no-store')
                self.assertEqual(json.load(response)['accessToken'],'fixture-transient')
            self.catalog.operations.collect_token.assert_called_once_with({'tenantId':'fixture','method':'aliases'})
        finally: server.close()

    def test_recording_endpoints_are_local_authenticated_and_do_not_require_account(self):
        recorder = Mock()
        recorder.status.return_value = {'state':'idle', 'recording':False}
        recorder.start.return_value = {'state':'starting'}
        recorder.stop.return_value = {'state':'stopping'}
        server = module.CatalogServer(None, catalog=self.catalog, recording=recorder)
        try:
            url = server.config['url'] + '/environments/sandbox/recording'
            headers = {'Authorization':'Bearer '+server.config['token'], 'Content-Type':'application/json'}
            for extra in ({'Authorization':'Bearer wrong'}, {'Origin':'https://merchant.invalid'}):
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url+'/start', data=b'{}', headers={**headers, **extra}))
                self.assertEqual(error.exception.code, 403)
            recorder.start.assert_not_called()
            with urlopen(Request(url, headers=headers)) as response:
                self.assertEqual(json.load(response)['state'], 'idle')
            with urlopen(Request(url+'/start', data=b'{"requestId":"fixture"}', headers=headers)) as response:
                self.assertEqual(json.load(response)['state'], 'starting')
            recorder.start.assert_called_once_with({'requestId':'fixture','environment':'sandbox'})
            with urlopen(Request(url+'/stop', data=b'{}', headers=headers)) as response:
                self.assertEqual(json.load(response)['state'], 'stopping')
            self.assertEqual(self.calls, [])
        finally: server.close()
        recorder.close.assert_called_once()

    def test_file_picker_requires_auth_and_works_before_account_connection(self):
        picker = Mock()
        job = {'requestId':'12345678-1234-1234-1234-123456789abc', 'environment':'sandbox', 'status':'pending'}
        picker.start.return_value = job
        picker.status.return_value = {**job, 'status':'selected', 'credentialsFile':'/tmp/account.json'}
        server = module.CatalogServer(None, catalog=self.catalog, file_picker=picker)
        try:
            url = server.config['url'] + '/environments/sandbox/credentials/picker'
            headers = {'Authorization':'Bearer '+server.config['token'], 'Content-Type':'application/json'}
            for extra in [{'Authorization':'Bearer wrong'}, {'Origin':'https://merchant.invalid'}]:
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url, data=b'{}', headers={**headers, **extra}))
                self.assertEqual(error.exception.code, 403)
            picker.start.assert_not_called()
            with urlopen(Request(url, data=b'{}', headers=headers)) as response:
                self.assertEqual(json.load(response), job)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            picker.start.assert_called_once_with('sandbox')
            with urlopen(Request(url+'/'+job['requestId'], headers=headers)) as response:
                self.assertEqual(json.load(response)['credentialsFile'], '/tmp/account.json')
            picker.status.assert_called_once_with('sandbox', job['requestId'])
            self.assertEqual(self.calls, [])
        finally: server.close()
        picker.close.assert_called_once()


class FakeWorkflow:
    """Stands in for adapter_deploy.AdapterWorkflow; records calls and returns synthetic, secret-marked data."""
    CID = 'CAP' + 'b' * 32

    def __init__(self, environment, calls, style='reveal'):
        self.environment, self.calls, self.style = environment, calls, style

    def profile(self, capture_id):
        self.calls.append(('profile', self.environment, capture_id))
        return {'captureId': capture_id, 'harSha256': 'f' * 64, 'profile': {
            'version': 1, 'page': {'host': 'shop.invalid'}, 'style': self.style, 'confidence': 'medium',
            'provider': {'name': None, 'example': None},
            'frames': [{'url': 'https://pay.invalid/frame', 'origin': 'https://pay.invalid', 'crossOrigin': True,
                        'cardFields': [{'role': 'card_number', 'selector': 'input[name="pan"]', 'hints': []}]}],
            'cardRequests': [{'entry': 3, 'host': 'pay.invalid', 'method': 'POST', 'path': '/v1/orders/123456/pay',
                              'pathPattern': '/v1/orders/*/pay', 'status': 200, 'refusal': None,
                              'fields': [{'role': 'card_number', 'location': 'json', 'path': '$.card', 'form': 'spaced'}]}],
            'limits': ['The browser capture precedes VGS transformation.'], 'evidence': [],
            'SECRET_BODY': '4111111111111111'}}

    def draft(self, capture_id, name=None):
        self.calls.append(('draft', self.environment, capture_id, name))
        unresolved = [{'what': 'Write the encrypt function.'}] if self.style == 'encrypt-capture' else []
        return {'captureId': capture_id, 'bundle': {'style': self.style, 'name': 'pay-invalid-reveal', 'unresolved': unresolved,
            'sources': {'reveal.star': 'SECRET FUNCTION SOURCE'}, 'session': {'allowed_hosts': ['pay.invalid']}, 'notes': [],
            'operations': [{'step': 'destination', 'host': 'pay.invalid', 'action': 'guarded'},
                           {'step': 'function', 'key': 'reveal', 'file': 'reveal.star', 'extension_point': 'route.request',
                            'inputs': [{'name': 'SECRET_INPUT'}], 'sha256': 'a' * 64},
                           {'step': 'adapter', 'name': 'pay-invalid-reveal'},
                           {'step': 'binding', 'key': 'b0', 'function': 'reveal', 'enabled': False,
                            'when': {'host': 'pay.invalid', 'method': 'POST', 'path': '/v1/orders/*/pay'},
                            'inputs': {'pan_fields': 'SECRET_FIELD_MAP'}}]}}

    def deploy(self, capture_id, enable=False):
        self.calls.append(('deploy', self.environment, capture_id, enable))
        return {'status': 'deployed', 'adapter': {'id': 'ADfixture', 'name': 'pay-invalid-reveal'}, 'bindingsEnabled': enable,
                'session': {'adapter': 'ADfixture', 'allowed_hosts': ['pay.invalid']}, 'sources': {'x': 'SECRET FUNCTION SOURCE'},
                'rollback': [{'method': 'PATCH', 'path': '/agent-gateway-adapter-destinations/AXfixture',
                              'attributes': {'functions': [{'id': 'FNx', 'inputs': {'pan_fields': 'SECRET_FIELD_MAP'}}]}},
                             {'method': 'DELETE', 'path': '/functions/FNx'}, {'note': 'Repoint bindings to version 1.'}]}

    def cancel(self):
        self.calls.append(('cancel', self.environment))

    def automatic(self, capture_id, log=None):
        self.calls.append(('automatic', self.environment, capture_id, log is not None))
        return {'captureId': capture_id, 'status': 'no-card-traffic'}


class AdaptRouteTests(unittest.TestCase):
    """The Recording view's adapt routes, with a fake workflow."""
    setUp, tearDown = CatalogTests.setUp, CatalogTests.tearDown

    def server(self, style='reveal', **flags):
        self.workflow_calls = []
        self.recorder = Mock()
        return module.CatalogServer(None, catalog=self.catalog, recording=flags.pop('recording', self.recorder),
                                    adapt_workflow=lambda env: FakeWorkflow(env, self.workflow_calls, style), **flags)

    def post(self, server, path, body, token=True, extra=None):
        headers = {'Content-Type': 'application/json', **({'Authorization': 'Bearer ' + server.config['token']} if token else {}), **(extra or {})}
        try:
            with urlopen(Request(server.config['url'] + path, data=json.dumps(body).encode(), headers=headers)) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            text = error.read()
            return error.code, (json.loads(text) if text.startswith(b'{') else None)

    def get(self, server, path):
        with urlopen(Request(server.config['url'] + path, headers={'Authorization': 'Bearer ' + server.config['token']})) as response:
            return json.load(response)

    def test_adapt_requires_auth_and_returns_a_panel_safe_summary(self):
        server = self.server()
        try:
            path = '/environments/sandbox/recording/adapt'
            for token, extra in ((False, None), (True, {'Origin': 'https://merchant.invalid'})):
                self.assertEqual(self.post(server, path, {'captureId': FakeWorkflow.CID}, token, extra)[0], 403)
            self.assertEqual(self.workflow_calls, [])
            status, data = self.post(server, path, {'captureId': FakeWorkflow.CID})
            self.assertEqual(status, 200)
            self.assertEqual([c[0] for c in self.workflow_calls], ['profile', 'draft'])
            self.assertEqual(self.workflow_calls[0][1], 'sandbox')
            self.assertEqual(data['style'], 'reveal')
            self.assertEqual(data['pageHost'], 'shop.invalid')
            self.assertEqual(data['cardFrames'], [{'origin': 'https://pay.invalid', 'crossOrigin': True, 'roles': ['card_number']}])
            self.assertEqual(data['cardRequests'][0]['pathPattern'], '/v1/orders/*/pay')
            self.assertEqual(data['plan']['functions'], [{'file': 'reveal.star', 'sha256': 'a' * 64, 'extensionPoint': 'route.request'}])
            self.assertEqual(data['plan']['bindings'], [{'key': 'b0', 'when': {'host': 'pay.invalid', 'method': 'POST', 'path': '/v1/orders/*/pay'}}])
            self.assertEqual(data['session'], {'adapter': 'pay-invalid-reveal', 'allowedHosts': ['pay.invalid']})
            self.assertFalse(data['deployEnabled'])
            self.assertIn('./awg start --review', data['deployReason'])
            text = json.dumps(data)
            for secret in ('SECRET', '4111111111111111', '123456'):
                self.assertNotIn(secret, text)
            for bad in ({}, {'captureId': 'CAPnot-valid'}, {'captureId': FakeWorkflow.CID, 'extra': 1},
                        {'captureId': FakeWorkflow.CID, 'name': '../x'}):
                status, data = self.post(server, path, bad)
                self.assertEqual(status, 400)
                self.assertIn('adaptError', data)
            self.assertEqual(self.calls, [])
        finally: server.close()

    def test_deploy_is_refused_without_the_helper_flag(self):
        server = self.server()
        try:
            status, data = self.post(server, '/environments/sandbox/recording/adapt/deploy',
                                     {'captureId': FakeWorkflow.CID, 'enable': False, 'requestId': '12345678-1234-1234-1234-123456789abc'})
            self.assertEqual(status, 403)
            self.assertEqual(set(data), {'adaptError'})
            self.assertIn('./awg start --review', data['adaptError'])
            self.assertEqual(self.workflow_calls, [])
        finally: server.close()

    def test_deploy_with_the_flag_runs_as_a_job_and_returns_only_identifiers(self):
        server = self.server(adapter_deploy=True)
        try:
            status, data = self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID})
            self.assertTrue(data['deployEnabled'])
            self.assertIsNone(data['deployReason'])
            rid = '12345678-1234-1234-1234-123456789abc'
            body = {'captureId': FakeWorkflow.CID, 'enable': True, 'requestId': rid}
            status, job = self.post(server, '/environments/sandbox/recording/adapt/deploy', body)
            self.assertEqual(status, 200)
            self.assertEqual(job['requestId'], rid)
            for _ in range(100):
                job = self.get(server, '/environments/sandbox/recording/adapt/deploy/' + rid)
                if job['status'] != 'running': break
                time.sleep(.02)
            self.assertEqual(job['status'], 'deployed')
            self.assertEqual(job['result']['adapter'], {'id': 'ADfixture', 'name': 'pay-invalid-reveal'})
            self.assertNotIn('SECRET', json.dumps(job))
            # Repeating the request ID returns the same job; it never deploys twice.
            self.assertEqual(self.post(server, '/environments/sandbox/recording/adapt/deploy', body)[1]['status'], 'deployed')
            self.assertEqual([c for c in self.workflow_calls if c[0] == 'deploy'], [('deploy', 'sandbox', FakeWorkflow.CID, True)])
            status, data = self.post(server, '/environments/live/recording/adapt/deploy',
                                     {**body, 'requestId': '22345678-1234-1234-1234-123456789abc'})
            self.assertEqual((status, set(data)), (403, {'adaptError'}))
            status, data = self.post(server, '/environments/sandbox/recording/adapt/deploy', {**body, 'enable': 'yes'})
            self.assertEqual(status, 400)
            # Rollback steps keep only where to act, never a binding's prior inputs.
            self.assertEqual(job['result']['rollback'], [{'method': 'PATCH', 'path': '/agent-gateway-adapter-destinations/AXfixture'},
                                                         {'method': 'DELETE', 'path': '/functions/FNx'},
                                                         {'note': 'Repoint bindings to version 1.'}])
            # The status of a job is read in its own environment only.
            with self.assertRaises(HTTPError) as error:
                self.get(server, '/environments/dev/recording/adapt/deploy/' + rid)
            self.assertEqual(error.exception.code, 404)
            # A reused request ID that names another recording is refused.
            status, data = self.post(server, '/environments/sandbox/recording/adapt/deploy', {**body, 'captureId': 'CAP' + 'd' * 32})
            self.assertEqual((status, set(data)), (409, {'adaptError'}))
        finally: server.close()

    def test_deploy_jobs_are_bounded_and_running_jobs_are_kept(self):
        server = self.server(adapter_deploy=True)
        try:
            server.adapt_jobs['00000000-0000-0000-0000-000000000000'] = {'requestId': '00000000-0000-0000-0000-000000000000',
                'captureId': 'CAP' + 'e' * 32, 'environment': 'sandbox', 'status': 'running'}
            for i in range(module.ADAPT_JOBS + 5):
                server.adapt_jobs[f'{i:08d}-0000-0000-0000-000000000001'] = {'requestId': f'{i:08d}-0000-0000-0000-000000000001',
                    'captureId': 'CAP' + 'f' * 32, 'environment': 'sandbox', 'status': 'deployed'}
            status, _ = self.post(server, '/environments/sandbox/recording/adapt/deploy',
                                  {'captureId': FakeWorkflow.CID, 'enable': False, 'requestId': '12345678-1234-1234-1234-123456789abc'})
            self.assertEqual(status, 200)
            self.assertLessEqual(len(server.adapt_jobs), module.ADAPT_JOBS)
            self.assertIn('00000000-0000-0000-0000-000000000000', server.adapt_jobs, 'a running job is never dropped')
            self.assertNotIn('00000000-0000-0000-0000-000000000001', server.adapt_jobs, 'the oldest finished job goes first')
        finally: server.close()

    def test_helper_shutdown_asks_workflows_to_cancel(self):
        server = self.server(recording=None, auto_adapt=True)
        try:
            self.assertEqual(server.recording.adapt_cancel, server.cancel_adapt)
            server.cancel_adapt()
            self.assertIn(('cancel', server.registry.default), self.workflow_calls)
        finally: server.close()
        server = self.server(recording=None)
        try: self.assertIsNone(server.recording.adapt_cancel)
        finally: server.close()

    def test_encrypted_frames_are_not_deployable(self):
        server = self.server(style='encrypt-capture', adapter_deploy=True)
        try:
            data = self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID})[1]
            self.assertEqual(data['style'], 'encrypt-capture')
            self.assertEqual(data['unresolved'], ['Write the encrypt function.'])
            self.assertFalse(data['deployEnabled'])
        finally: server.close()

    def test_workflow_errors_are_safe_and_missing_workflow_does_not_stop_the_helper(self):
        def broken(env): raise ImportError('SECRET')
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock(), adapt_workflow=broken)
        try:
            self.assertIsNone(server.adapt)
            status, data = self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID})
            self.assertEqual(status, 503)
            self.assertNotIn('SECRET', json.dumps(data))
        finally: server.close()
        class Refusing(FakeWorkflow):
            def profile(self, capture_id): raise ValueError('Capture not found.')
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock(), adapt_workflow=lambda env: Refusing(env, []))
        try:
            self.assertEqual(self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID}),
                             (400, {'adaptError': 'Capture not found.'}))
        finally: server.close()

    def test_auto_adapt_wires_the_recorder_to_the_workflow(self):
        server = self.server(recording=None, auto_adapt=True, auto_record_url='https://shop.invalid/checkout')
        try:
            self.assertEqual(server.recording.adapt, server.automatic_adapt)
            self.assertEqual(server.recording.status()['autoStart'], {'url': 'https://shop.invalid/checkout'})
            self.assertEqual(server.recording.adapt(FakeWorkflow.CID, log={'entries': []}, environment='sandbox')['status'], 'no-card-traffic')
            self.assertEqual(self.workflow_calls[-1], ('automatic', 'sandbox', FakeWorkflow.CID, True))
        finally: server.close()
        server = self.server(recording=None)
        try:
            self.assertIsNone(server.recording.adapt)
            self.assertNotIn('autoAdapt', server.recording.status())
        finally: server.close()


class PinnedWorkflow(FakeWorkflow):
    """The workflow with a pinned draft: draft reports a digest and gate, deploy checks `expected`."""
    DIGEST = 'c' * 64

    def __init__(self, environment, calls, style='reveal', unfinished=(), edited=False):
        super().__init__(environment, calls, style)
        self.unfinished, self.edited = list(unfinished), edited

    def draft(self, capture_id, name=None):
        result = super().draft(capture_id, name)
        return {**result, 'bundleSha256': self.DIGEST, 'edited': self.edited, 'unfinished': self.unfinished,
                'warnings': ['Bindings start disabled.']}

    def deploy(self, capture_id, enable=False, expected=None):
        self.calls.append(('deploy', self.environment, capture_id, enable, expected))
        if expected is not None and expected != self.DIGEST:
            raise ValueError('The draft changed after it was shown. Review it again before deploying.')
        return {'status': 'deployed', 'adapter': {'id': 'ADfixture', 'name': 'pay-invalid-reveal'}}


class DraftPinTests(unittest.TestCase):
    setUp, tearDown = CatalogTests.setUp, CatalogTests.tearDown
    post, get = AdaptRouteTests.post, AdaptRouteTests.get

    def server(self, **options):
        self.workflow_calls = []
        return module.CatalogServer(None, catalog=self.catalog, recording=Mock(), adapter_deploy=True,
                                    adapt_workflow=lambda env: PinnedWorkflow(env, self.workflow_calls, **options))

    def deploy(self, server, rid, **extra):
        body = {'captureId': FakeWorkflow.CID, 'enable': False, 'requestId': rid, **extra}
        status, job = self.post(server, '/environments/sandbox/recording/adapt/deploy', body)
        for _ in range(100):
            if status != 200 or job['status'] != 'running': break
            job = self.get(server, '/environments/sandbox/recording/adapt/deploy/' + rid)
            time.sleep(.02)
        return status, job

    def test_summary_reports_digest_edits_and_the_deploy_gate(self):
        server = self.server(edited=True, unfinished=['sources/reveal.star:3: complete this'])
        try:
            data = self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID})[1]
            self.assertEqual(data['bundleSha256'], PinnedWorkflow.DIGEST)
            self.assertIs(data['edited'], True)
            self.assertEqual(data['warnings'], ['Bindings start disabled.'])
            self.assertEqual(data['unresolved'], ['sources/reveal.star:3: complete this'])
            self.assertFalse(data['deployEnabled'], 'unfinished is the gate when the workflow reports it')
        finally: server.close()
        server = self.server(style='encrypt-capture', unfinished=[])
        try:
            data = self.post(server, '/environments/sandbox/recording/adapt', {'captureId': FakeWorkflow.CID})[1]
            self.assertEqual(data['unresolved'], [], 'the draft\'s prose items are not the gate once unfinished is present')
            self.assertTrue(data['deployEnabled'])
        finally: server.close()

    def test_deploy_pins_the_reviewed_draft(self):
        server = self.server()
        try:
            status, job = self.deploy(server, '12345678-1234-1234-1234-123456789abc', expected=PinnedWorkflow.DIGEST)
            self.assertEqual((status, job['status']), (200, 'deployed'))
            self.assertEqual(self.workflow_calls[-1][-1], PinnedWorkflow.DIGEST)
            status, job = self.deploy(server, '22345678-1234-1234-1234-123456789abc', expected='d' * 64)
            self.assertEqual(job['status'], 'failed')
            self.assertIn('changed after it was shown', job['error'])
            status, data = self.post(server, '/environments/sandbox/recording/adapt/deploy',
                                     {'captureId': FakeWorkflow.CID, 'enable': False,
                                      'requestId': '32345678-1234-1234-1234-123456789abc', 'expected': 'not-a-digest'})
            self.assertEqual((status, set(data)), (400, {'adaptError'}))
        finally: server.close()

    def test_an_older_workflow_without_the_pin_still_deploys(self):
        self.workflow_calls = []
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock(), adapter_deploy=True,
                                      adapt_workflow=lambda env: FakeWorkflow(env, self.workflow_calls))
        try:
            status, job = self.deploy(server, '12345678-1234-1234-1234-123456789abc', expected='e' * 64)
            self.assertEqual(job['status'], 'deployed')
            self.assertEqual(self.workflow_calls[-1], ('deploy', 'sandbox', FakeWorkflow.CID, False))
        finally: server.close()


class FollowRouteTests(unittest.TestCase):
    setUp, tearDown = CatalogTests.setUp, CatalogTests.tearDown
    post = AdaptRouteTests.post

    def test_follow_routes_check_the_card_session_and_need_follow_mode(self):
        self.attributes['session_aliases'] = [{'format': 'card_number', 'value': 'synthetic-standin'}]
        self.saved.write_text(json.dumps({'data': {'id': 'RSFIRST', 'attributes': self.attributes}}))
        recorder = Mock()
        recorder.follow.return_value = {'state': 'recording', 'follow': True}
        recorder.pause.return_value = {'state': 'idle', 'followMode': {'paused': True}}
        server = module.CatalogServer(None, catalog=self.catalog, recording=recorder, auto_adapt=True, auto_follow=True,
                                      adapt_workflow=lambda env: FakeWorkflow(env, []))
        try:
            self.assertTrue(server.config['autoFollow'])
            status, data = self.post(server, '/environments/dev/recording/follow', {'sessionId': 'RSFIRST'})
            self.assertEqual((status, data['state']), (200, 'recording'))
            recorder.follow.assert_called_with({'sessionId': 'RSFIRST', 'environment': 'dev', 'card': True})
            self.post(server, '/environments/dev/recording/follow', {'sessionId': 'RSMISSING'})
            recorder.follow.assert_called_with({'sessionId': 'RSMISSING', 'environment': 'dev', 'card': False})
            self.assertEqual(self.post(server, '/environments/dev/recording/follow/pause', {'paused': True})[0], 200)
            recorder.pause.assert_called_with(True)
            for path, body in (('/recording/follow', {'sessionId': 'RSFIRST', 'extra': 1}), ('/recording/follow/pause', {})):
                status, data = self.post(server, '/environments/dev' + path, body)
                self.assertEqual((status, set(data)), (400, {'recordingError'}))
            self.assertNotIn('synthetic-standin', json.dumps(recorder.follow.call_args_list, default=str))
            self.assertEqual(self.calls, [], 'no account call to decide')
        finally: server.close()
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock(), auto_adapt=True,
                                      adapt_workflow=lambda env: FakeWorkflow(env, []))
        try: self.assertNotIn('autoFollow', server.config)
        finally: server.close()


class RelaunchTests(unittest.TestCase):
    """Cloud browsers: relaunch mode wiring and the launcher's marker line."""
    setUp, tearDown = CatalogTests.setUp, CatalogTests.tearDown

    def server(self, **options):
        return module.CatalogServer(None, catalog=self.catalog, recording=Mock(), auto_adapt=True, auto_follow=True,
                                    adapt_workflow=lambda env: FakeWorkflow(env, []), **options)

    def test_marker_once_only_in_relaunch_mode_and_only_for_a_different_session(self):
        import io
        adapted = {'status': 'adapted', 'session': {'id': 'RSNEW', 'allowedHosts': ['pay.invalid']},
                   'adapter': {'id': 'ADx', 'name': 'x'}}
        run = {'captureId': 'CAP' + 'a' * 32, 'sessionId': 'RSFIRST', 'follow': True}
        server = self.server(adapt_relaunch=True)
        try:
            self.assertTrue(server.config['adaptRelaunch'])
            out = io.StringIO()
            server.announce_adapted(adapted, run, out=out)
            server.announce_adapted(adapted, run, out=out)
            for result, other in ((adapted, {**run, 'sessionId': 'RSNEW'}), ({**adapted, 'status': 'unchanged'}, run),
                                  ({**adapted, 'session': {'id': 'RS bad;echo'}}, run), (adapted, {**run, 'follow': False}),
                                  ({**adapted, 'session': None}, run)):
                server.announce_adapted(result, other, out=out)
            self.assertEqual(out.getvalue(), 'AWG_ADAPTED_SESSION=RSNEW\n')
        finally: server.close()
        server = self.server()
        try:
            out = io.StringIO()
            server.announce_adapted(adapted, run, out=out)
            self.assertEqual(out.getvalue(), '', 'never without --adapt-relaunch')
            self.assertNotIn('adaptRelaunch', server.config)
        finally: server.close()

    def test_relaunch_and_connect_file_reach_the_recorder_and_the_summary(self):
        connect = Path(self.root.name) / 'connect'
        server = module.CatalogServer(None, catalog=self.catalog, auto_adapt=True, auto_follow=True, adapt_relaunch=True,
                                      recording_connect_file=connect, adapt_workflow=lambda env: FakeWorkflow(env, []))
        try:
            self.assertEqual(server.recording.connect_file, connect)
            self.assertTrue(server.recording.relaunch)
            self.assertEqual(server.recording.on_terminal, server.announce_adapted)
            self.assertTrue(server.recording.status()['adaptRelaunch'])
            self.assertNotIn(str(connect), json.dumps(server.config))
        finally: server.close()
        summary = module.adapt_summary({'captureId': 'CAP' + 'a' * 32, 'profile': {}, 'draft': {}}, 'sandbox', True, True)
        self.assertIs(summary['relaunch'], True)


class CardAutofillTests(unittest.TestCase):
    """Stand-in card fill: the manifest declares the content script, and the helper bakes the default."""
    setUp, tearDown = CatalogTests.setUp, CatalogTests.tearDown

    def test_manifest_declares_the_fill_script_in_all_frames_without_new_permissions(self):
        from session_proxy_extension import write_extension
        for managed in (False, True):
            folder = Path(self.root.name) / f'extension-{managed}'
            write_extension(folder, 'https://sandbox.vgsapi.io/reveal-sessions/RSFIXTURE.pac', {},
                            {'scheme': 'http', 'host': '127.0.0.1', 'port': 9}, None, session_id='RSFIXTURE',
                            expires_at='2099-01-01T00:00:00Z',
                            catalog={'url': 'http://127.0.0.1:1', 'token': 'fixture', 'cardAutofill': False}, managed_route=managed)
            manifest = json.loads((folder / 'manifest.json').read_text())
            self.assertEqual(manifest['content_scripts'], [{'matches': ['http://*/*', 'https://*/*'], 'js': ['fill-card.js'],
                                                            'all_frames': True, 'run_at': 'document_idle'}])
            self.assertNotIn('scripting', manifest['permissions'])
            self.assertNotIn('tabs', manifest['permissions'])
            self.assertTrue((folder / 'fill-card.js').is_file())
            self.assertIn('"cardAutofill": false', (folder / 'background.js').read_text())

    def test_card_autofill_keyword_defaults_on(self):
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock())
        try: self.assertIs(server.config['cardAutofill'], True)
        finally: server.close()
        server = module.CatalogServer(None, catalog=self.catalog, recording=Mock(), card_autofill=False)
        try: self.assertIs(server.config['cardAutofill'], False)
        finally: server.close()


if __name__ == '__main__': unittest.main()
