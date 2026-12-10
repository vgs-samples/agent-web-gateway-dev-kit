"""Fresh adapter sessions through the journaled creation path, with a fake catalog. Offline."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from datetime import date

from adapter_session import MAX_HOSTS, fresh_session, public_test_card_storer, request_id
from session_operations import private_json, validated_options

OLD = 'RSoldfixture'
NEW = 'RSnewfixture'
PAN_ALIAS, CVC_ALIAS = 'tok_sandbox_fixturepan0000000000000', 'tok_sandbox_fixturecvc0000000000000'
SECRETS = ('tok_sandbox_', 'fixture-proxy-password', '4111111111111111', 'standin-4242')


class FakeOperations:
    def __init__(self, directory, outcome='complete', running_polls=0, raise_on_create=None):
        self.directory, self.environment, self.tenant = Path(directory), 'sandbox', 'tntfixture'
        self.tokenizer_socket = None
        self.outcome, self.running_polls, self.raise_on_create = outcome, running_polls, raise_on_create
        self.created, self.polls = [], 0

    def job_path(self, rid):
        return self.directory / '.proxy-control-operations' / (rid + '.json')

    def create(self, options):
        if self.raise_on_create:
            raise self.raise_on_create
        self.created.append(options)
        private_json(self.job_path(options['requestId']), {'requestId': options['requestId'], 'status': 'running',
                                                           'fingerprint': 'x'})
        if self.outcome == 'complete':
            card = options.get('card') or {'number': {'bin': '411111', 'length': 16}}
            private_json(self.directory / (NEW + '.request.json'), {'data': {'attributes': {
                'cards': [{'number': {'alias': PAN_ALIAS, 'bin': card['number']['bin'],
                                      'length': card['number']['length']}}]}}})
        return {'requestId': options['requestId'], 'status': 'running'}

    def status(self, rid):
        self.polls += 1
        record = json.loads(self.job_path(rid).read_text())
        if self.polls <= self.running_polls:
            return {'requestId': rid, 'status': 'running'}
        if self.outcome == 'complete':
            return {'requestId': rid, 'status': 'complete', 'sessionId': NEW,
                    'tokens': [{'format': 'card_number', 'value': 'standin-4242'}]}
        if self.outcome == 'failed':
            return {'requestId': rid, 'status': 'failed', 'error': 'VGS rejected session creation (HTTP 400).'}
        return {**{k: v for k, v in record.items() if k != 'fingerprint'}, 'status': self.outcome}


class FreshSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.ops = FakeOperations(self.dir)
        self.catalog = SimpleNamespace(operations=self.ops, tenant='tntfixture',
                                       saved=lambda sid: self.dir / (sid + '.json'))
        self.clock = [0.0]

    def tearDown(self):
        self.temp.cleanup()

    def save_old(self, hosts=('shop.example',), tokenizer=True, adapter='', card=('411111', 16), response=True,
                 request=True, tokens=('card_number', 'card_cvc'), egress=None):
        attrs = {'cards': [{'number': {'alias': PAN_ALIAS, 'bin': card[0], 'length': card[1], 'storage': 'PERSISTENT'},
                            'cvc': {'alias': CVC_ALIAS, 'length': 3, 'storage': 'VOLATILE'}}]}
        if egress:
            attrs['egress_proxy_settings'] = egress
        if hosts:
            attrs['allowed_hosts'] = list(hosts)
        if adapter:
            attrs['adapter'] = adapter
        if request:
            private_json(self.dir / (OLD + '.request.json'), {'data': {'type': 'reveal-sessions', 'attributes': attrs}})
        if response:
            private_json(self.dir / (OLD + '.json'), {'data': {'id': OLD, 'attributes': {
                'allowed_hosts': list(hosts), 'proxy': {'url': 'https://RSold:fixture-proxy-password@proxy.example'},
                'tokens': [{'format': f, 'value': 'standin-4242'} for f in tokens]}}})
        if tokenizer:
            # Recompute the journal exactly as Operations.create writes it for a tokenizer session.
            rid = '0123abcd-0000-4000-8000-000000000000'
            options = validated_options({'requestId': rid, 'source': 'tokenizer', 'allowedHosts': list(hosts),
                                         'adapter': adapter}, 'sandbox')
            fingerprint = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()
            private_json(self.ops.job_path(rid), {'requestId': rid, 'status': 'complete', 'fingerprint': fingerprint,
                                                  'sessionId': OLD, 'tokens': [{'value': 'standin-4242'}]})
            socket_file = self.dir / 'tokenizer.sock'
            socket_file.write_text('')
            self.ops.tokenizer_socket = str(socket_file)

    def run_fresh(self, **kwargs):
        def sleep(seconds):
            self.clock[0] += seconds
        args = {'adapter': 'ADfixture', 'allowed_hosts': ['api.pay.example', 'SHOP.example.']}
        args.update(kwargs)
        return fresh_session(self.catalog, OLD, sleep=sleep, monotonic=lambda: self.clock[0], timeout=5, **args)

    def assert_safe(self, result):
        self.assertEqual(set(result), {'status', 'sessionId', 'allowedHosts', 'message', 'requestId'})
        text = json.dumps(result)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_created_from_tokenizer_with_union_of_hosts_and_adapter(self):
        self.save_old()
        self.ops.running_polls = 2
        result = self.run_fresh()
        self.assert_safe(result)
        self.assertEqual((result['status'], result['sessionId']), ('created', NEW))
        self.assertEqual(result['allowedHosts'], ['shop.example', 'api.pay.example'])
        self.assertEqual(self.ops.created, [{'requestId': result['requestId'], 'source': 'tokenizer',
                                             'allowedHosts': ['shop.example', 'api.pay.example'],
                                             'adapter': 'ADfixture'}])
        self.assertEqual(result['requestId'], request_id('tntfixture', OLD, 'ADfixture',
                                                         ['shop.example', 'api.pay.example']))
        self.assertIn('ADfixture', result['message'])

    def test_empty_adapter_creates_a_session_with_hosts_only(self):
        self.save_old()
        result = self.run_fresh(adapter='')
        self.assert_safe(result)
        self.assertEqual(result['status'], 'created')
        self.assertEqual(self.ops.created[0]['adapter'], '')
        self.assertIn('no adapter', result['message'])
        self.assertNotEqual(result['requestId'], self.run_fresh()['requestId'])

    def test_public_test_card_storer(self):
        calls = []
        card = {'number': {'alias': 'tok_sandbox_x', 'bin': '411111', 'length': 16, 'storage': 'PERSISTENT'},
                'cvc': {'alias': 'tok_sandbox_y', 'length': 3, 'storage': 'VOLATILE'}}

        def tokenize(client, supplied, method):
            calls.append((method, supplied))
            if method in failing:
                raise ValueError('refused')
            return {'card': card}
        catalog = SimpleNamespace(client=SimpleNamespace(environment='sandbox'))
        failing = set()
        store = public_test_card_storer(catalog, today=date(2026, 12, 10), tokenize=tokenize)
        self.assertEqual(store(), card)
        self.assertEqual(calls, [('cards', {'pan': '4111111111111111', 'cvc': '123', 'exp_month': 12, 'exp_year': 29})])
        calls.clear(); failing.add('cards')
        self.assertEqual(store(), card)
        self.assertEqual([m for m, _ in calls], ['cards', 'aliases'])
        failing.add('aliases')
        with self.assertRaises(ValueError):
            store()
        with self.assertRaises(ValueError):
            public_test_card_storer(SimpleNamespace(client=SimpleNamespace(environment='live')), tokenize=tokenize)

    def test_repeat_is_idempotent(self):
        self.save_old()
        first = self.run_fresh()
        second = self.run_fresh()
        self.assertEqual(len(self.ops.created), 1)
        self.assertEqual((first['status'], second['status']), ('created', 'created'))
        self.assertEqual(first['requestId'], second['requestId'])
        self.assertNotEqual(first['requestId'], self.run_fresh(adapter='ADother')['requestId'])

    def test_failed_and_unknown(self):
        self.save_old()
        self.ops.outcome = 'failed'
        result = self.run_fresh()
        self.assert_safe(result)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('HTTP 400', result['message'])
        self.assertIn('ADfixture', result['message'])
        for outcome, polls in (('unknown', 0), ('complete', 1000)):  # unconfirmed, or still running at timeout
            with self.subTest(outcome=outcome):
                self.tearDown(); self.setUp(); self.save_old()
                self.ops.outcome, self.ops.running_polls = outcome, polls
                result = self.run_fresh()
                self.assert_safe(result)
                self.assertEqual((result['status'], result['sessionId']), ('unknown', None))
                self.assertIn('will not be resubmitted', result['message'])
                self.assertEqual(len(self.ops.created), 1)

    def test_create_errors(self):
        self.save_old()
        self.ops.raise_on_create = ValueError('Configure an egress profile or choose an egress type')
        self.assertEqual(self.run_fresh()['status'], 'failed')
        self.ops.raise_on_create = RuntimeError('boom')
        self.assertEqual(self.run_fresh()['status'], 'unknown')

    def test_host_limit_fails_without_truncating(self):
        self.save_old(hosts=[f'h{i}.example' for i in range(15)])
        result = self.run_fresh(allowed_hosts=[f'n{i}.example' for i in range(6)])
        self.assert_safe(result)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(len(result['allowedHosts']), 21)
        self.assertIn(str(MAX_HOSTS), result['message'])
        self.assertEqual(self.ops.created, [])
        self.assertEqual(self.run_fresh(allowed_hosts=['bad host'])['status'], 'failed')

    def test_unreproducible_sources_fail_with_instructions(self):
        cases = {'not tokenizer': {'tokenizer': False}, 'unsaved': None}
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                self.tearDown(); self.setUp()
                if kwargs is not None:
                    self.save_old(**kwargs)
                result = self.run_fresh()
                self.assert_safe(result)
                self.assertEqual(result['status'], 'failed')
                self.assertIn('ADfixture', result['message'])
                self.assertIn('Control Panel', result['message'])
                self.assertEqual(self.ops.created, [])
        self.tearDown(); self.setUp(); self.save_old()
        self.ops.tokenizer_socket = str(self.dir / 'missing.sock')
        result = self.run_fresh()
        self.assertEqual(result['status'], 'failed')
        self.assertIn('tokenizer', result['message'])
        for bad in ({'adapter': 'nope'}, {'adapter': None}):
            self.assertEqual(self.run_fresh(**bad)['status'], 'failed')
        self.assertEqual(fresh_session(self.catalog, '../RS', adapter='ADx', allowed_hosts=[])['status'], 'failed')

    def test_never_reuses_the_cached_cvc(self):
        # An aliases session with the old CVC alias must not be recreated from the saved request.
        self.save_old(tokenizer=False)
        self.assertEqual(self.run_fresh()['status'], 'failed')
        self.assertEqual(self.ops.created, [])

    def loaded_egress(self, **changes):
        proxy = {'scheme': 'http', 'hostname': 'egress.fixture.example', 'port': 8080, 'username': 'fixture-user',
                 'password': 'fixture-proxy-password', **changes}
        path = self.dir / 'loaded-egress.json'
        path.write_text(json.dumps(proxy))
        self.ops.egress_file = str(path)

    OLD_EGRESS = {'type': 'custom', 'scheme': 'http', 'hostname': 'EGRESS.fixture.example', 'port': 8080,
                  'username': 'fixture-user', 'password': 'fixture-proxy-password'}

    def test_helper_path_keeps_the_same_egress_proxy(self):
        self.save_old(egress=self.OLD_EGRESS)
        self.loaded_egress()
        result = self.run_fresh()
        self.assert_safe(result)
        self.assertEqual(result['status'], 'created')
        self.assertEqual(len(self.ops.created), 1)

    def test_helper_path_refuses_another_egress_proxy(self):
        for changes in ({'hostname': 'other.fixture.example'}, {'port': 9090}, None):
            with self.subTest(changes=changes):
                self.tearDown(); self.setUp(); self.save_old(egress=self.OLD_EGRESS)
                if changes is not None:
                    self.loaded_egress(**changes)  # None: no proxy loaded in the panel at all
                calls = []
                result = self.run_fresh(fresh_test_card=lambda: calls.append(1))
                self.assert_safe(result)
                self.assertEqual(result['status'], 'failed')
                self.assertIn('different egress proxy', result['message'])
                self.assertNotIn('fixture.example', result['message'])
                self.assertEqual((self.ops.created, calls), ([], []))

    def test_stored_card_is_never_stored_twice_when_creation_fails(self):
        fresh = {'number': {'alias': 'tok_sandbox_freshpan00000000000000', 'bin': '411111', 'length': 16,
                            'storage': 'PERSISTENT'},
                 'cvc': {'alias': 'tok_sandbox_freshcvc00000000000000', 'length': 3, 'storage': 'VOLATILE'}}
        self.save_old(tokenizer=False)
        self.ops.raise_on_create = ValueError('Configure an egress profile or choose an egress type')
        calls = []
        first = self.run_fresh(fresh_test_card=lambda: calls.append(1) or fresh)
        self.assertEqual(first['status'], 'failed')
        again = self.run_fresh(fresh_test_card=lambda: calls.append(1) or fresh)
        self.assert_safe(again)
        self.assertEqual(again['status'], 'failed')
        self.assertIn('already stored', again['message'])
        self.assertEqual(len(calls), 1)

    def test_public_test_card_hook(self):
        fresh = {'number': {'alias': 'tok_sandbox_freshpan00000000000000', 'bin': '411111', 'length': 16,
                            'storage': 'PERSISTENT'},
                 'cvc': {'alias': 'tok_sandbox_freshcvc00000000000000', 'length': 3, 'storage': 'VOLATILE'}}
        self.save_old(tokenizer=False)
        calls = []
        result = self.run_fresh(fresh_test_card=lambda: calls.append(1) or fresh)
        self.assert_safe(result)
        self.assertEqual(result['status'], 'created')
        self.assertEqual(self.ops.created[0]['source'], 'aliases')
        self.assertEqual(self.ops.created[0]['card']['cvc']['alias'], fresh['cvc']['alias'])
        self.assertNotEqual(self.ops.created[0]['card']['cvc']['alias'], CVC_ALIAS)
        self.run_fresh(fresh_test_card=lambda: calls.append(1) or fresh)
        self.assertEqual(len(calls), 1)  # a repeat finds the job and stores no second card
        # Another card is never replaced by the test card.
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False, card=('555555', 16))
        self.assertEqual(self.run_fresh(fresh_test_card=lambda: fresh)['status'], 'failed')
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False)
        result = self.run_fresh(fresh_test_card=lambda: (_ for _ in ()).throw(RuntimeError('tok_sandbox_leak')))
        self.assert_safe(result)
        self.assertEqual(result['status'], 'failed')


class FakeRun:
    """Stands in for subprocess.run; the real awg script is never executed."""

    def __init__(self, directory, returncode=0, stdout=None, timeout=False, save=True):
        self.directory, self.returncode, self.timeout, self.save = directory, returncode, timeout, save
        self.stdout = stdout if stdout is not None else (
            'Stored the VGS test card (4111 ... 1111) and got fresh aliases.\n'
            '{\n  "id": "RSwrapfixture",\n  "allowed_hosts": ["shop.example"],\n'
            '  "proxy": "https://RSwrapfixture:fixture-proxy-password@proxy.example",\n'
            '  "alias": "tok_sandbox_fixturepan0000000000000"\n}\n'
            'Session saved to /private/state/sessions/RSwrapfixture.json\n')
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.timeout:
            raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))
        if self.returncode == 0 and self.save:
            private_json(self.directory / 'RSwrapfixture.json', {'data': {'id': 'RSwrapfixture'}})
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr='standin-4242 secret detail')


class WrapperSessionTests(FreshSessionTests):
    """Case (c): sessions made by ./awg are recreated through `awg session`."""

    def setUp(self):
        super().setUp()
        self.wrapper = self.dir / 'awg'
        self.wrapper.write_text('#!/bin/sh\nexit 99\n')

    def wrap(self, runner=None, **kwargs):
        self.runner = runner or FakeRun(self.dir)
        return self.run_fresh(kit_wrapper=str(self.wrapper), run=self.runner, wrapper_timeout=33, **kwargs)

    def test_created_with_exact_argument_list(self):
        self.save_old(tokenizer=False)
        result = self.wrap()
        self.assert_safe(result)
        self.assertEqual((result['status'], result['sessionId']), ('created', 'RSwrapfixture'))
        (command, kwargs), = self.runner.calls
        self.assertEqual(command, [str(self.wrapper), 'session', '--adapter', 'ADfixture',
                                   'shop.example,api.pay.example'])
        self.assertIs(kwargs['shell'], False)
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(kwargs['timeout'], 33)
        self.assertEqual(self.ops.created, [])
        self.assertNotIn('Session saved to', json.dumps(result))
        again = self.wrap()  # a repeat answers from the journal without running the wrapper
        self.assertEqual(again['sessionId'], 'RSwrapfixture')
        self.assertEqual(self.runner.calls, [])

    def test_empty_adapter_omits_the_flag(self):
        self.save_old(tokenizer=False, hosts=())
        result = self.wrap(adapter='', allowed_hosts=[])
        self.assertEqual(result['status'], 'created')
        self.assertEqual(self.runner.calls[0][0], [str(self.wrapper), 'session'])

    def test_a_failure_that_created_nothing_may_run_again(self):
        self.save_old(tokenizer=False)
        result = self.wrap(FakeRun(self.dir, returncode=1, stdout='Cards API answered: HTTP 403\n'))
        self.assert_safe(result)
        self.assertEqual((result['status'], result['sessionId']), ('failed', None))
        self.assertIn('private helper log', result['message'])
        self.assertNotIn('403', result['message'])
        self.assertIsNone(self.runner.calls[0][1]['stderr'])  # inherited: the reason reaches the helper's log
        again = self.wrap()  # nothing was created, so the wrapper runs again and now succeeds
        self.assertEqual((again['status'], again['sessionId']), ('created', 'RSwrapfixture'))
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.wrap()['sessionId'], 'RSwrapfixture')  # and a created result is final
        self.assertEqual(self.runner.calls, [])
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False)
        self.assertEqual(self.wrap(FakeRun(self.dir, timeout=False))['status'], 'created')

    EGRESS = {'type': 'custom', 'scheme': 'http', 'hostname': 'egress.fixture.example', 'port': 8080,
              'username': 'fixture-user', 'password': 'fixture-proxy-password'}

    def save_profiles(self, *rows):
        path = self.dir / 'egress-profiles.json'
        path.write_text(json.dumps({'version': 1, 'profiles': [
            {'id': f'{i:032x}', 'name': name, 'proxy': proxy} for i, (name, proxy) in enumerate(rows, 1)]}))
        path.chmod(0o600)
        return path

    def test_egress_session_reuses_its_saved_proxy_by_name(self):
        self.save_old(tokenizer=False, egress=self.EGRESS)
        other = {**self.EGRESS, 'hostname': 'other.fixture.example'}
        path = self.save_profiles(('Other proxy', other), ('Home proxy', {**self.EGRESS, 'hostname': 'EGRESS.fixture.example'}))
        result = self.wrap(environ={'PATH': '/usr/bin'}, egress_file=path)
        self.assert_safe(result)
        self.assertEqual(result['status'], 'created')
        env = self.runner.calls[0][1]['env']
        self.assertEqual(env, {'PATH': '/usr/bin', 'AWG_EGRESS': 'Home proxy'})
        text = json.dumps(result) + json.dumps([p.read_text() for p in self.dir.glob('.adapter-session-wrapper/*.json')])
        for detail in ('egress.fixture.example', 'fixture-user', 'Home proxy', 'fixture-proxy-password'):
            self.assertNotIn(detail, text)

    def test_egress_inherited_from_awg_adapt_is_left_alone(self):
        self.save_old(tokenizer=False, egress=self.EGRESS)
        result = self.wrap(environ={'AWG_EGRESS': 'Home proxy'}, egress_file=self.dir / 'absent.json')
        self.assertEqual(result['status'], 'created')
        self.assertIsNone(self.runner.calls[0][1]['env'])  # inherited unchanged

    def test_unidentified_egress_refuses_the_wrapper(self):
        for setup in ('no profiles', 'no match', 'response only'):
            with self.subTest(setup=setup):
                self.tearDown(); self.setUp()
                if setup == 'response only':  # the saved request is gone; only the response shows a proxy
                    self.save_old(tokenizer=False, request=False)
                    path = self.dir / (OLD + '.json')
                    doc = json.loads(path.read_text())
                    doc['data']['attributes']['egress_proxy_settings'] = {'hostname': 'egress.fixture.example', 'port': 8080}
                    private_json(path, doc)
                else:
                    self.save_old(tokenizer=False, egress=self.EGRESS)
                profiles = self.save_profiles(('Other', {**self.EGRESS, 'port': 9090})) if setup == 'no match' \
                    else self.dir / 'absent.json'
                result = self.wrap(environ={}, egress_file=profiles)
                self.assert_safe(result)
                self.assertEqual(result['status'], 'failed')
                self.assertIn('AWG_EGRESS', result['message'])
                self.assertNotIn('egress.fixture.example', result['message'])
                self.assertEqual(self.runner.calls, [])
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False)  # no proxy at all: environment untouched
        self.assertEqual(self.wrap(environ={})['status'], 'created')
        self.assertIsNone(self.runner.calls[0][1]['env'])

    def test_wrapper_that_cannot_start_may_run_again(self):
        self.save_old(tokenizer=False)

        def missing(command, **kwargs):
            raise FileNotFoundError(command[0])
        self.assertEqual(self.run_fresh(kit_wrapper=str(self.wrapper), run=missing)['status'], 'failed')
        self.assertEqual(self.wrap()['status'], 'created')

    def test_failure_timeout_and_unconfirmed_are_never_rerun(self):
        cases = [('unknown', FakeRun(self.dir, returncode=1)), ('unknown', FakeRun(self.dir, timeout=True)),
                 ('unknown', FakeRun(self.dir, stdout='no id here')), ('unknown', FakeRun(self.dir, save=False)),
                 ('unknown', FakeRun(self.dir, stdout='"id": "RSa"\n"id": "RSb"'))]
        # The first case exits non-zero after printing a session ID: it may have created one.
        for expected, runner in cases:
            with self.subTest(expected=expected, runner=vars(runner)):
                self.tearDown(); self.setUp(); self.save_old(tokenizer=False)
                runner.directory = self.dir
                result = self.wrap(runner)
                self.assert_safe(result)
                self.assertEqual((result['status'], result['sessionId']), (expected, None))
                self.assertNotIn('secret detail', json.dumps(result))
                again = self.wrap()
                self.assertEqual(again['status'], expected)
                self.assertEqual(self.runner.calls, [])

    def test_wrapper_origin_needs_no_card_metadata(self):
        # Plain ./awg sessions: only <sid>.json, no request file, no BIN or length anywhere.
        self.save_old(tokenizer=False, request=False)
        result = self.wrap()
        self.assert_safe(result)
        self.assertEqual(result['status'], 'created')
        self.assertEqual(len(self.runner.calls), 1)

    def test_helper_origin_never_uses_the_wrapper(self):
        # Any helper journal record naming the session means the helper made it, whatever its source.
        self.save_old(tokenizer=False)
        private_json(self.ops.job_path('0123abcd-0000-4000-8000-00000000aaaa'),
                     {'requestId': 'x', 'status': 'complete', 'fingerprint': 'aliases-source', 'sessionId': OLD})
        result = self.wrap()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.runner.calls, [])
        self.assertIn('Control Panel', result['message'])

    def test_text_session_is_refused(self):
        self.save_old(tokenizer=False, request=False, tokens=('text',))
        result = self.wrap()
        self.assert_safe(result)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('without a card', result['message'])
        self.assertEqual(self.runner.calls, [])
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False, request=False, tokens=())
        self.assertEqual(self.wrap()['status'], 'failed')

    def test_wrapper_path_requires_a_regular_file(self):
        for setup in ('symlink', 'missing', 'relative', 'directory'):
            with self.subTest(wrapper=setup):
                self.tearDown(); self.setUp(); self.save_old(tokenizer=False)
                target = self.wrapper
                if setup == 'symlink':
                    target = self.dir / 'link-awg'
                    target.symlink_to(self.wrapper)
                elif setup == 'missing':
                    target = self.dir / 'absent-awg'
                elif setup == 'directory':
                    target = self.dir / 'dir-awg'
                    target.mkdir()
                runner = FakeRun(self.dir)
                path = 'awg' if setup == 'relative' else str(target)
                result = self.run_fresh(kit_wrapper=path, run=runner)
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(runner.calls, [])

    def test_order_of_preference(self):
        self.save_old()  # tokenizer session: (a) wins over the wrapper
        self.assertEqual(self.wrap()['status'], 'created')
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(len(self.ops.created), 1)
        self.tearDown(); self.setUp(); self.save_old(tokenizer=False)
        hook = []
        result = self.wrap(fresh_test_card=lambda: hook.append(1))  # (c) wins over the hook
        self.assertEqual(result['status'], 'created')
        self.assertEqual((hook, len(self.runner.calls)), ([], 1))


if __name__ == '__main__':
    unittest.main()
