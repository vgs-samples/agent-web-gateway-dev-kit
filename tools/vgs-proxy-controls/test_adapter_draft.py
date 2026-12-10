"""Adapter draft bundles and the generic reveal function, offline with synthetic profiles.

The function tests execute reveal.star under Python with explicit host doubles. That is
an approximation of its logic and syntax, not a Larky run: Starlark and Python differ
(strings, built-ins, frozen values). The Larky run is examples/adapters/generic-reveal/
tests.mjs, which needs the pinned runtime and Docker.
"""
import ast
import copy
import hashlib
import json
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

import adapter_draft
from adapter_draft import (MAX_INPUTS, MAX_SOURCE_BYTES, TEMPLATE, TODO_MARKER, draft, json_path_segments,
                           unresolved_sources)

_HERE = Path(__file__).resolve()
ROOT = _HERE.parents[2] if len(_HERE.parents) > 2 else _HERE.parent  # shallow in an extracted package
EXAMPLE = ROOT / 'examples' / 'adapters' / 'generic-reveal'
BUNDLE_KEYS = {'version', 'style', 'name', 'spec', 'sources', 'session', 'operations', 'fixtures', 'unresolved', 'notes'}
VAULT = {'4242424242424242': '4111111111111111', '999': '123'}


def request(host='payments.example', method='POST', path='/v1/checkouts/abc123', pattern='/v1/checkouts/*',
            content_type='application/x-www-form-urlencoded; charset=UTF-8', fields=(), entry=3, refusal=None):
    return {'entry': entry, 'requestId': 'fixture', 'host': host, 'method': method, 'path': path,
            'pathPattern': pattern, 'contentType': content_type, 'frameOrigin': 'https://' + host, 'status': 200,
            'fields': list(fields), 'refusal': refusal}


def field(role, path, location='form', form='exact'):
    return {'role': role, 'location': location, 'path': path, 'form': form}


def profile(style, requests=(), provider=None, encryption=None, frames=()):
    return {'version': 1, 'page': {'host': 'shop.example'}, 'frames': list(frames), 'cardRequests': list(requests),
            'encryption': encryption or {'suspected': False, 'ciphertextFields': [], 'keySources': []},
            'style': style, 'confidence': 'medium', 'evidence': [], 'provider': provider or {}, 'limits': []}


OPPWA_LIKE = profile('reveal', [
    request(fields=[field('card_number', 'card.number', form='spaced')], entry=4),
    request(fields=[field('card_cvc', 'card.cvv')], entry=5),
], provider={'name': 'Fixture Pay', 'example': None})
JSON_LIKE = profile('reveal', [request(
    host='api.pay.example', path='/v2/payments', pattern='/v2/payments', content_type='application/json',
    fields=[field('card_number', '$.payment.card.number', 'json'), field('card_cvc', "$.payment['card'].cvc", 'json'),
            field('card_number', '$.items[0].pan', 'json')])])


# ---- Python approximation of the Larky host ----

class StarlarkFail(Exception):
    pass


def star_type(value):
    for kind, name in ((bool, 'bool'), (int, 'int'), (float, 'float'), (str, 'string'), (list, 'list'),
                       (dict, 'dict'), (tuple, 'tuple')):
        if isinstance(value, kind):
            return name
    return 'NoneType' if value is None else 'function'


def run_function(source, req, inputs, vault=VAULT, reveal_override=None):
    path = '/' + req['url'].split('://', 1)[1].split('/', 1)[1] if '://' in req['url'] else req['url']
    code = '\n'.join(line for line in source.splitlines()
                     if not line.startswith('load(') and line.strip() != 'adapter_input = None')
    state = {'body': req['body'], 'reveals': []}

    def fail(message):
        raise StarlarkFail(message)

    def reveal(values):
        state['reveals'].extend(values)
        if reveal_override:
            return reveal_override(values)
        for value in values:
            if value not in vault:
                fail('ALIAS_UNAVAILABLE')
        return [vault[v] for v in values]

    message = SimpleNamespace(body=lambda: state['body'], uri=lambda: path,
                              headers=lambda: list(req['headers'].items()),
                              set_body=lambda value: state.__setitem__('body', value))
    namespace = {'vault': SimpleNamespace(reveal=reveal), 'json': SimpleNamespace(loads=json.loads, dumps=json.dumps),
                 'adapter_input': lambda _input, name: inputs.get(name), 'fail': fail, 'type': star_type,
                 '__builtins__': __builtins__}
    exec(compile(code, 'reveal.star', 'exec'), namespace)
    namespace['process'](message, {})
    return state


def json_get(document, path):
    node = document
    for key in json_path_segments(path):
        node = node[key]
    return node


class BundleShapeTests(unittest.TestCase):
    def check_common(self, bundle, style):
        self.assertEqual(set(bundle), BUNDLE_KEYS)
        self.assertEqual(bundle['version'], 1)
        self.assertEqual(bundle['style'], style)
        self.assertTrue(re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', bundle['name']), bundle['name'])
        for op in bundle['operations']:
            if op['step'] == 'destination':
                self.assertEqual(op['action'], 'guarded')
            if op['step'] == 'binding':
                self.assertIs(op['enabled'], False)
        steps = [op['step'] for op in bundle['operations']]
        order = {'destination': 0, 'function': 1, 'adapter': 2, 'binding': 3}
        self.assertEqual(steps, sorted(steps, key=order.get))
        text = json.dumps(bundle)
        self.assertNotIn('${', text)
        self.assertIsNone(re.search(r'/(?:Users|home)/', text))
        for item in bundle['unresolved']:
            self.assertIsInstance(item['what'], str)

    def test_no_card_traffic_is_empty_and_asks_for_a_capture(self):
        bundle = draft(profile('no-card-traffic'))
        self.check_common(bundle, 'no-card-traffic')
        self.assertIsNone(bundle['spec'])
        self.assertEqual((bundle['sources'], bundle['operations'], bundle['fixtures']), ({}, [], []))
        self.assertEqual(bundle['session']['allowed_hosts'], [])
        self.assertIn('stand-ins typed into the card form', bundle['unresolved'][0]['what'])

    def test_default_swap_drafts_destinations_only(self):
        bundle = draft(profile('default-swap', [request(host='API.Pay.example', fields=[field('card_number', 'n')]),
                                                request(host='api.pay.example', entry=9)]))
        self.check_common(bundle, 'default-swap')
        self.assertIsNone(bundle['spec'])
        self.assertEqual(bundle['sources'], {})
        self.assertEqual(bundle['operations'], [{'step': 'destination', 'host': 'api.pay.example', 'action': 'guarded'}])
        self.assertEqual(bundle['session']['allowed_hosts'], ['api.pay.example'])
        self.assertTrue(any('unverified until a run through the gateway' in n for n in bundle['notes']))

    def test_encrypt_capture_points_to_evidence_without_inventing_crypto(self):
        enc = {'suspected': True,
               'ciphertextFields': [{'entry': 7, 'host': 'shop.example', 'path': '/checkout',
                                     'fieldPath': '$.paymentMethod.encryptedCardNumber', 'shape': 'jwe'}],
               'keySources': [{'entry': 2, 'host': 'checkoutshopper-live.adyen.com', 'path': '/sf.html', 'kind': 'html'}]}
        frames = [{'url': 'https://checkoutshopper-live.adyen.com/sf.html', 'origin': 'https://checkoutshopper-live.adyen.com',
                   'parentOrigin': 'https://shop.example', 'crossOrigin': True, 'cardFields': [{'role': 'card_number'}]}]
        bundle = draft(profile('encrypt-capture', provider={'name': 'Adyen', 'example': 'examples/adapters/adyen'}, encryption=enc,
                               frames=frames))
        self.check_common(bundle, 'encrypt-capture')
        self.assertEqual(bundle['name'], 'adyen')
        self.assertEqual(set(bundle['sources']), {'capture.star', 'encrypt.star'})
        self.assertEqual(bundle['session']['allowed_hosts'], ['checkoutshopper-live.adyen.com', 'shop.example'])
        self.assertEqual([op['step'] for op in bundle['operations']],
                         ['destination', 'destination', 'function', 'function', 'adapter', 'binding', 'binding'])
        spec = bundle['spec']
        self.assertEqual({k: f['extension_point'] for k, f in spec['functions'].items()},
                         {'capture': 'route.response', 'encrypt': 'route.request'})
        self.assertEqual([(b['function'], b['when']) for b in spec['bindings']],
                         [('capture', {'host': 'checkoutshopper-live.adyen.com', 'method': 'GET', 'path': '/sf*html'}),
                          ('encrypt', {'host': 'shop.example', 'method': 'POST', 'path': '/checkout'})])
        self.assertTrue(all(b['enabled'] is False for b in spec['bindings']))
        self.assertTrue(bundle['unresolved'])  # deploy refuses until the TODOs are gone
        self.assertEqual(bundle['unresolved'], unresolved_sources(bundle['sources']))
        encrypt, capture = bundle['sources']['encrypt.star'], bundle['sources']['capture.star']
        self.assertIn('"$.paymentMethod.encryptedCardNumber": "number",', encrypt)
        self.assertIn('[["paymentMethod", "encryptedCardNumber"]]', encrypt)
        self.assertIn('examples/adapters/adyen', encrypt)
        self.assertIn('checkoutshopper-live.adyen.com  /sf.html  html', capture)
        self.assertIn('KEY_START = ""', capture)  # an unrecognised kind leaves the markers to the agent
        text = json.dumps(bundle)
        for expected in ('_template-cse', 'local-larky.md', 'https://checkoutshopper-live.adyen.com'):
            self.assertIn(expected, text)

    def test_reveal_merges_requests_on_one_route_into_one_binding(self):
        bundle = draft(OPPWA_LIKE)
        self.check_common(bundle, 'reveal')
        self.assertEqual(bundle['name'], 'fixture-pay-reveal')
        spec = bundle['spec']
        self.assertEqual(len(spec['bindings']), 1)
        inputs = spec['bindings'][0]['inputs']
        self.assertEqual(inputs['content_type'], {'from': 'constant', 'value': 'form'})
        self.assertEqual(json.loads(inputs['pan_fields']['value']), ['card.number'])
        self.assertEqual(json.loads(inputs['cvc_fields']['value']), ['card.cvv'])
        self.assertEqual(inputs['path_glob']['value'], '/v1/checkouts/*')
        self.assertEqual(spec['bindings'][0]['when'], {'host': 'payments.example', 'method': 'POST', 'path': '/v1/checkouts/*'})
        self.assertEqual([op['step'] for op in bundle['operations']], ['destination', 'function', 'adapter', 'binding'])
        fn_op, binding_op = bundle['operations'][1], bundle['operations'][3]
        self.assertEqual((fn_op['key'], binding_op['function']), ('reveal', 'reveal'))
        self.assertEqual(fn_op['inputs'], spec['functions']['reveal']['inputs'])
        self.assertTrue(all(f['function'] == 'reveal' for f in bundle['fixtures']))
        self.assertEqual(bundle['session']['allowed_hosts'], ['payments.example'])
        self.assertEqual({f['expect'] for f in bundle['fixtures']}, {'reveal', 'passthrough'})

    def test_spec_matches_the_sitecheck_format_and_limits(self):
        for prof in (OPPWA_LIKE, JSON_LIKE):
            bundle = draft(prof)
            spec = bundle['spec']
            self.assertEqual(set(spec), {'name', 'hosts', 'functions', 'bindings'})
            self.assertEqual(spec['name'], bundle['name'])
            for key, fn in spec['functions'].items():
                self.assertEqual(set(fn), {'file', 'extension_point', 'inputs'})
                self.assertIn(fn['file'], bundle['sources'])
                self.assertIn(fn['extension_point'], ('route.request', 'route.response'))
                self.assertLessEqual(len(fn['inputs']), MAX_INPUTS)
                for i in fn['inputs']:
                    self.assertEqual(set(i), {'name', 'required'})
                self.assertLessEqual(len(bundle['sources'][fn['file']].encode()), MAX_SOURCE_BYTES)
            keys = [b['key'] for b in spec['bindings']]
            self.assertEqual(len(keys), len(set(keys)))
            for b in spec['bindings']:
                self.assertEqual(set(b), {'key', 'function', 'enabled', 'when', 'inputs'})
                self.assertIs(b['enabled'], False)
                self.assertIn(b['function'], spec['functions'])
                self.assertEqual(set(b['when']), {'host', 'method', 'path'})
                self.assertIn(b['when']['host'], spec['hosts'])
                declared = {i['name'] for i in spec['functions'][b['function']]['inputs']}
                required = {i['name'] for i in spec['functions'][b['function']]['inputs'] if i['required']}
                self.assertLessEqual(set(b['inputs']), declared)
                self.assertLessEqual(required, set(b['inputs']))
                for source in b['inputs'].values():
                    self.assertEqual(source['from'], 'constant')
                    self.assertIsInstance(source['value'], str)

    def test_json_paths_become_key_arrays(self):
        bundle = draft(JSON_LIKE)
        inputs = bundle['spec']['bindings'][0]['inputs']
        self.assertEqual(json.loads(inputs['pan_fields']['value']), [['items', 0, 'pan'], ['payment', 'card', 'number']])
        self.assertEqual(json.loads(inputs['cvc_fields']['value']), [['payment', 'card', 'cvc']])
        self.assertEqual(json_path_segments('$.a-b["c d"][2]'), ['a-b', 'c d', 2])
        for bad in ('card.number', '$', '$..card', '$.card[*]', '$.a[?(@.x)]', None):
            self.assertIsNone(json_path_segments(bad))

    def test_unsupported_shapes_are_unresolved_not_faked(self):
        prof = profile('reveal', [
            request(host='a.example', fields=[field('card_number', 'card', form='base64')]),
            request(host='b.example', fields=[field('card_number', 'pan', location='query')]),
            request(host='c.example', content_type='text/plain', fields=[field('card_number', 'pan')]),
            request(host='d.example', content_type='application/json', fields=[field('card_number', '$..pan', 'json')]),
            request(host='e.example', fields=[field('card_number', 'x', form='json-in-string')]),
            request(host='f.example', fields=[field('card_number', 'card.number')]),
            request(host='f.example', content_type='application/json', entry=11,
                    fields=[field('card_cvc', '$.cvc', 'json')]),
        ])
        bundle = draft(prof)
        self.check_common(bundle, 'reveal')
        self.assertIsNone(bundle['spec'])
        self.assertEqual(bundle['sources'], {})
        self.assertEqual(len(bundle['unresolved']), 6)
        self.assertEqual(bundle['operations'], [])
        self.assertIn('base64', json.dumps(bundle['unresolved']))
        self.assertIn('different content types', json.dumps(bundle['unresolved']))

    def test_non_ascii_form_names_are_unresolved(self):
        prof = profile('reveal', [request(fields=[field('card_number', 'numéro_carte'), field('card_cvc', 'cvc')])])
        bundle = draft(prof)
        self.assertIsNone(bundle['spec'])
        self.assertEqual(len(bundle['unresolved']), 1)
        self.assertIn('not plain ASCII', bundle['unresolved'][0]['what'])
        ok = draft(profile('reveal', [request(fields=[field('card_number', 'card.number')])]))
        self.assertEqual(len(ok['spec']['bindings']), 1)

    def test_partial_profiles_keep_supported_routes(self):
        prof = copy.deepcopy(OPPWA_LIKE)
        prof['cardRequests'].append(request(host='other.example', fields=[field('card_number', 'pan', form='embedded')],
                                            refusal='host_not_allowed'))
        bundle = draft(prof)
        self.assertEqual([b['when']['host'] for b in bundle['spec']['bindings']], ['payments.example'])
        self.assertEqual(len(bundle['unresolved']), 1)
        self.assertTrue(any('host_not_allowed' in n for n in bundle['notes']))

    def test_overlapping_routes_are_flagged(self):
        prof = profile('reveal', [request(fields=[field('card_number', 'n')]),
                                  request(pattern='/v1/checkouts/*/pay', fields=[field('card_cvc', 'c')])])
        bundle = draft(prof)
        self.assertEqual(len(bundle['spec']['bindings']), 2)
        self.assertTrue(any('destination_overlap' in n for n in bundle['notes']))

    def test_deterministic_and_hashed(self):
        first, second = draft(copy.deepcopy(JSON_LIKE)), draft(copy.deepcopy(JSON_LIKE))
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        source = TEMPLATE.read_text(encoding='utf-8')
        op = next(op for op in first['operations'] if op['step'] == 'function')
        self.assertEqual(op['sha256'], hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(first['sources']['reveal.star'], source)

    def test_names_and_invalid_profiles(self):
        self.assertEqual(draft(OPPWA_LIKE, name='toast-reveal')['spec']['name'], 'toast-reveal')
        self.assertEqual(draft(profile('default-swap', [request(host='ws-api.toasttab.com')]))['name'],
                         'ws-api-toasttab-com')
        for bad in ('', '-x', 'a/b', 'x' * 64, 7):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                draft(OPPWA_LIKE, name=bad)
        for prof in (None, {}, {'version': 2, 'style': 'reveal'}, {'version': 1, 'style': 'magic'}):
            with self.subTest(profile=prof), self.assertRaises(ValueError):
                draft(prof)


def starlark_subset_errors(source):
    """Python-AST approximation of the Starlark rules the functions must follow."""
    tree = ast.parse('\n'.join(l for l in source.splitlines() if not l.startswith('load(')))
    banned = (ast.While, ast.Try, ast.Import, ast.ImportFrom, ast.ClassDef, ast.Global, ast.Nonlocal, ast.Yield,
              ast.JoinedStr, ast.With, ast.Lambda, ast.AsyncFunctionDef, ast.Raise, ast.Set)
    errors = [type(n).__name__ for n in ast.walk(tree) if isinstance(n, banned)]
    errors += ['is' for n in ast.walk(tree) if isinstance(n, ast.Compare)
               and any(isinstance(op, (ast.Is, ast.IsNot)) for op in n.ops)]
    errors += ['top-level ' + type(n).__name__ for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.Assign))]
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            calls = {c.func.id for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            if node.name in calls & defined:
                errors.append('recursion ' + node.name)
    return errors


ENCRYPT_PROFILE = profile('encrypt-capture', [request(host='shop.example', method='PUT', path='/api/pay/123456',
                                                      pattern='/api/pay/*', content_type='application/json', entry=9)],
                          encryption={'suspected': True, 'ciphertextFields': [
                              {'entry': 9, 'host': 'shop.example', 'path': '/api/pay/123456',
                               'fieldPath': '$.card.encryptedNumber', 'shape': 'jwe'},
                              {'entry': 9, 'host': 'shop.example', 'path': '/api/pay/123456',
                               'fieldPath': '$.card.encryptedSecurityCode', 'shape': 'jwe'},
                              {'entry': 9, 'host': 'shop.example', 'path': '/api/pay/123456',
                               'fieldPath': 'payload > $.blob', 'shape': 'base64'}],
                              'keySources': [{'entry': 4, 'host': 'keys.pay.example', 'path': '/v1/key', 'kind': 'pem'}]},
                          provider={'name': 'Fixture Pay', 'example': None})


def draft_profile_without_keys():
    prof = copy.deepcopy(ENCRYPT_PROFILE)
    prof['encryption']['keySources'] = []
    return prof


class EncryptScaffoldTests(unittest.TestCase):
    def test_scaffold_fills_evidence_and_keeps_todos(self):
        bundle = draft(ENCRYPT_PROFILE)
        capture, encrypt = bundle['sources']['capture.star'], bundle['sources']['encrypt.star']
        self.assertNotIn(TODO_MARKER, capture)  # a PEM key needs no marker choice
        self.assertIn('KEY_START = "-----BEGIN PUBLIC KEY-----"', capture)
        self.assertIn('CIPHER_FIELDS = [["card", "encryptedNumber"], ["card", "encryptedSecurityCode"]]', encrypt)
        self.assertIn('"$.card.encryptedNumber": "number",', encrypt)
        self.assertIn('"$.card.encryptedSecurityCode": "cvc",', encrypt)
        self.assertIn('payload > $.blob', encrypt)  # nested ciphertext is listed for a person, not handled
        whens = [(b['function'], b['when']) for b in bundle['spec']['bindings']]
        self.assertEqual(whens, [('capture', {'host': 'keys.pay.example', 'method': 'GET', 'path': '/v1/key'}),
                                 ('encrypt', {'host': 'shop.example', 'method': 'PUT', 'path': '/api/pay/*'})])
        files = {u['file'] for u in bundle['unresolved']}
        self.assertEqual(files, {'encrypt.star'})
        for item in bundle['unresolved']:
            self.assertIn(TODO_MARKER, encrypt.splitlines()[item['line'] - 1])
        for name, source in bundle['sources'].items():
            with self.subTest(source=name):
                self.assertEqual(starlark_subset_errors(source), [])
                self.assertNotIn('@@', source)
                self.assertIn('load("@vgs//vault", vault="vault")', source)

    def scaffold_namespace(self, stored=None):
        puts = []
        session = SimpleNamespace(get=lambda k: stored, put=lambda k, v: puts.append((k, v)),
                                  card=lambda label=None: SimpleNamespace(number='alias-pan', cvc='alias-cvc'),
                                  context=lambda k: None)
        def fail(message): raise StarlarkFail(message)
        vault = SimpleNamespace(reveal=lambda a: self.fail('a passthrough fixture must not reveal'))
        return puts, {'session': session, 'vault': vault, 'json': SimpleNamespace(loads=json.loads, dumps=json.dumps),
                      'adapter_input': lambda i, n: None, 'fail': fail, 'type': star_type}

    def run_scaffold(self, source, namespace, message):
        code = '\n'.join(l for l in source.splitlines() if not l.startswith('load(') and l != 'adapter_input = None')
        exec(compile(code, 'scaffold.star', 'exec'), namespace)
        return namespace['process'](message, {})

    def test_passthrough_fixtures_cover_both_functions_and_pass_through_unfinished_scaffolds(self):
        for prof in (ENCRYPT_PROFILE, draft_profile_without_keys()):
            bundle = draft(prof)
            fixtures = {f['function']: f for f in bundle['fixtures']}
            self.assertEqual(set(fixtures), {'capture', 'encrypt'})
            for f in fixtures.values():
                self.assertEqual(f['expect'], 'passthrough')
                self.assertEqual(f['inputs'], {})
            self.assertIn('response', fixtures['capture'])
            self.assertNotIn('request', fixtures['capture'])
            self.assertIn('request', fixtures['encrypt'])
            # The TODO functions still fail(); the fixtures must never reach them.
            for name, phase in (('capture.star', 'response'), ('encrypt.star', 'request')):
                fixture = fixtures[name.split('.')[0]][phase]
                puts, ns = self.scaffold_namespace(stored='PEM')
                state = {'body': fixture['body']}
                message = SimpleNamespace(body=lambda: state['body'], set_body=lambda v: state.__setitem__('body', v))
                self.run_scaffold(bundle['sources'][name], ns, message)
                self.assertEqual((state['body'], puts), (fixture['body'], []))
        when = next(b['when'] for b in draft(ENCRYPT_PROFILE)['spec']['bindings'] if b['function'] == 'encrypt')
        request = next(f for f in draft(ENCRYPT_PROFILE)['fixtures'] if f['function'] == 'encrypt')['request']
        self.assertEqual((request['method'], request['url']), (when['method'], 'https://shop.example/api/pay/fixture'))

    def test_completed_scaffold_satisfies_the_deploy_plan(self):
        try:
            from adapter_deploy import plan, unfinished
        except ImportError as error:  # pragma: no cover - the package ships both modules
            self.skipTest(f'adapter_deploy is not importable here: {error}')
        bundle = draft(ENCRYPT_PROFILE)
        with self.assertRaises(ValueError):
            from adapter_deploy import deploy
            deploy(lambda value: self.fail('nothing may be sent'), SimpleNamespace(tenant='t'), 'sandbox', bundle)
        done = copy.deepcopy(bundle)
        done['sources'] = {name: '\n'.join(l for l in text.splitlines() if TODO_MARKER not in l)
                           for name, text in bundle['sources'].items()}
        self.assertEqual(unfinished(done), [])
        by_step, name = plan(done)
        self.assertEqual(name, bundle['name'])
        self.assertEqual([s['key'] for s in by_step['function']], ['capture', 'encrypt'])

    def test_template_headers_never_spell_the_marker(self):
        # Only actionable lines may carry the marker; otherwise a finished scaffold stays unresolved forever.
        for name in ('capture.star', 'encrypt.star'):
            text = (TEMPLATE.parent / name).read_text(encoding='utf-8')
            for line in text.splitlines():
                if TODO_MARKER in line:
                    self.assertTrue(line.strip().startswith('fail("' + TODO_MARKER), (name, line))
        bundle = draft(ENCRYPT_PROFILE)
        self.assertEqual(unresolved_sources({'capture.star': bundle['sources']['capture.star']}), [])
        done = {name: '\n'.join(l for l in text.splitlines() if TODO_MARKER not in l)
                for name, text in bundle['sources'].items()}
        self.assertEqual(unresolved_sources(done), [])

    def test_todo_rule(self):
        self.assertEqual(unresolved_sources({'a.star': 'x = 1\n'}), [])
        found = unresolved_sources({'b.star': 'x = 1\n# TODO(adapter-draft): set the key\n', 'a.star': 7})
        self.assertEqual([(u['file'], u['line']) for u in found], [('a.star', None), ('b.star', 2)])
        self.assertIn('b.star:2: set the key', found[1]['what'])
        bundle = draft(ENCRYPT_PROFILE)
        done = {name: '\n'.join(l for l in text.splitlines() if TODO_MARKER not in l)
                for name, text in bundle['sources'].items()}
        self.assertEqual(unresolved_sources(done), [])

    def test_missing_evidence_and_hostile_profile_text(self):
        prof = copy.deepcopy(ENCRYPT_PROFILE)
        prof['encryption'] = {'suspected': True, 'keySources': [], 'ciphertextFields': [
            {'entry': 1, 'host': 'shop.example', 'path': '/p', 'fieldPath': 'x${y}\nfail("TODO(adapter-draft)")',
             'shape': 'unknown'}]}
        bundle = draft(prof)
        text = json.dumps(bundle['sources'])
        self.assertNotIn('${', text)
        capture = bundle['sources']['capture.star']
        self.assertIn('no response carrying key material', capture)
        self.assertEqual([b['function'] for b in bundle['spec']['bindings']], ['encrypt'])
        for name, source in bundle['sources'].items():
            self.assertEqual(starlark_subset_errors(source), [], name)
        prof['encryption']['ciphertextFields'] = []
        self.assertIn('no ciphertext field was recognised', draft(prof)['sources']['encrypt.star'])

    def test_completed_scaffold_logic_under_python(self):
        """Replace the three TODO functions with a reversible fake envelope and run the rest (not a Larky run)."""
        source = draft(ENCRYPT_PROFILE)['sources']['encrypt.star']
        source = re.sub(r'fail\("TODO\(adapter-draft\): convert[^\n]*', 'return "K:" + stored', source)
        source = re.sub(r'fail\("TODO\(adapter-draft\): build[^\n]*', 'return role + "=" + value', source)
        source = re.sub(r'fail\("TODO\(adapter-draft\): encrypt[^\n]*', 'return "sealed(" + key + "," + text + ")"', source)
        code = '\n'.join(l for l in source.splitlines() if not l.startswith('load(') and l != 'adapter_input = None')
        reveals = []
        card = SimpleNamespace(number='alias-pan', cvc='alias-cvc')
        session = SimpleNamespace(get=lambda k: {'psp_public_key': 'PEM'}.get(k), card=lambda label=None: card,
                                  context=lambda k: {'expiry_month': '03'}.get(k))
        vault = SimpleNamespace(reveal=lambda a: reveals.extend(a) or [{'alias-pan': '4111111111111111',
                                                                         'alias-cvc': '123'}[x] for x in a])
        def fail(message): raise StarlarkFail(message)
        ns = {'session': session, 'vault': vault, 'json': SimpleNamespace(loads=json.loads, dumps=json.dumps),
              'adapter_input': lambda i, n: None, 'fail': fail, 'type': star_type}
        exec(compile(code, 'encrypt.star', 'exec'), ns)
        state = {'body': json.dumps({'card': {'encryptedNumber': 'browser-ct', 'expiry': 'keep'}, 'other': 1})}
        message = SimpleNamespace(body=lambda: state['body'], set_body=lambda v: state.__setitem__('body', v))
        ns['process'](message, {})
        self.assertEqual(json.loads(state['body']), {'card': {'encryptedNumber': 'sealed(K:PEM,number=4111111111111111)',
                                                              'expiry': 'keep'}, 'other': 1})
        self.assertEqual(reveals, ['alias-pan'])  # only the submitted field's value
        state['body'] = '{"unrelated": true}'
        ns['process'](message, {})
        self.assertEqual(state['body'], '{"unrelated": true}')
        session.get = lambda k: None
        state['body'] = json.dumps({'card': {'encryptedSecurityCode': 'browser-ct'}})
        with self.assertRaisesRegex(StarlarkFail, 'key was not captured'):
            ns['process'](message, {})


class RevealTemplateTests(unittest.TestCase):
    """Python approximation of the Starlark logic. Not a Larky run."""

    source = TEMPLATE.read_text(encoding='utf-8')

    def test_function_rules_and_starlark_subset(self):
        self.assertNotIn('${', self.source)
        self.assertLessEqual(len(self.source.encode()), MAX_SOURCE_BYTES)
        self.assertIn('load("@vgs//vault", vault="vault")', self.source)
        self.assertNotIn('4111', self.source)
        tree = ast.parse('\n'.join(l for l in self.source.splitlines() if not l.startswith('load(')))
        banned = (ast.While, ast.Try, ast.Import, ast.ImportFrom, ast.ClassDef, ast.Global, ast.Nonlocal, ast.Yield,
                  ast.JoinedStr, ast.With, ast.Lambda, ast.AsyncFunctionDef, ast.Raise, ast.Set)
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, banned)
            if isinstance(node, ast.Compare):
                self.assertFalse(any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops))
        for node in tree.body:  # Starlark allows no top-level if/for
            self.assertIsInstance(node, (ast.FunctionDef, ast.Assign))
        defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        for node in ast.walk(tree):  # no recursion
            if isinstance(node, ast.FunctionDef):
                calls = {c.func.id for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
                self.assertNotIn(node.name, calls & defined)

    @unittest.skipUnless(EXAMPLE.is_dir(), 'examples/adapters/generic-reveal is not shipped in the Control Panel '
                                           'package; parity is checked in the repository checkout')
    def test_example_copy_and_spec_match_the_draft(self):
        self.assertEqual((EXAMPLE / 'functions' / 'reveal.star').read_text(encoding='utf-8'), self.source)
        prof = profile('reveal', [request(fields=[field('card_number', 'card.number', form='spaced'),
                                                  field('card_cvc', 'card.cvv')])])
        spec = draft(prof, name='generic-reveal')['spec']
        spec['functions']['reveal']['file'] = 'functions/reveal.star'
        self.assertEqual(json.loads((EXAMPLE / 'adapter.json').read_text()), spec)

    def test_drafted_fixtures_behave_as_labelled(self):
        for prof in (OPPWA_LIKE, JSON_LIKE):
            bundle = draft(prof)
            for fx in bundle['fixtures']:
                with self.subTest(fixture=fx['name']):
                    self.assertNotIn('4111', json.dumps(fx['request']))
                    state = run_function(self.source, fx['request'], fx['inputs'])
                    if fx['expect'] == 'passthrough':
                        self.assertEqual(state['body'], fx['request']['body'])
                        self.assertEqual(state['reveals'], [])
                        continue
                    self.assertEqual(sorted(state['reveals']), sorted(fx['expected']['reveals']))
                    if fx['request']['headers']['Content-Type'].startswith('application/json'):
                        document = json.loads(state['body'])
                        for path, value in fx['expected']['written'].items():
                            self.assertEqual(json_get(document, path), value)
                        self.assertEqual(document['note'], 'a+b c&d')
                    else:
                        self.assertTrue(state['body'].endswith('&note=a%2Bb+c%26d'))
                        for name, value in fx['expected']['written'].items():
                            self.assertIn(name + '=' + value, state['body'])

    def form(self, body, path='/v1/checkouts/fixture', ctype='application/x-www-form-urlencoded', **inputs):
        config = {'content_type': 'form', 'pan_fields': '["card[number]","card.number"]',
                  'cvc_fields': '["card[cvc]"]', 'path_glob': '/v1/checkouts/*', **inputs}
        return run_function(self.source, {'url': path, 'headers': {'Content-Type': ctype}, 'body': body}, config)

    def test_form_reveal_preserves_everything_else(self):
        state = self.form('card%5Bnumber%5D=4242+4242+4242+4242&card[exp_month]=03&card[cvc]=999&x=a%2Bb+c%26d&flag')
        self.assertEqual(state['body'], 'card%5Bnumber%5D=4111111111111111&card[exp_month]=03&card[cvc]=123'
                                        '&x=a%2Bb+c%26d&flag')
        self.assertEqual(state['reveals'], ['4242424242424242', '999'])
        state = self.form('card[number]=4242424242424242&card[number]=4242424242424242')
        self.assertEqual(state['body'], 'card[number]=4111111111111111&card[number]=4111111111111111')

    def test_form_passthrough_cases(self):
        for body, kwargs in [('card[cvc]=999', {'path': '/v1/checkouts/x/logs'}),
                             ('card[cvc]=999', {'path': '/v1/other'}),
                             ('card[cvc]=999', {'ctype': 'application/json'}),
                             ('card[number]=&card[cvc]=', {}),
                             ('card[number]=%E2%80%A2%E2%80%A24242&card[cvc]=***', {}),
                             ('payment_method=pm_fixture', {}),
                             ('', {})]:
            with self.subTest(body=body, **kwargs):
                state = self.form(body, **kwargs)
                self.assertEqual((state['body'], state['reveals']), (body, []))
        state = self.form('card[cvc]=999', path='https://payments.example/v1/checkouts/abc?x=1')
        self.assertEqual(state['body'], 'card[cvc]=123')

    def test_dotted_routes_use_the_same_dotless_glob_in_binding_and_guard(self):
        prof = profile('reveal', [request(path='/v1/payment.json', pattern='/v1/payment.json',
                                          fields=[field('card_cvc', 'card[cvc]')])])
        bundle = draft(prof)
        binding = bundle['spec']['bindings'][0]
        self.assertEqual(binding['when']['path'], '/v1/payment*json')
        self.assertEqual(binding['inputs']['path_glob']['value'], binding['when']['path'])
        self.assertTrue(any('Literal dots' in n for n in bundle['notes']))
        self.assertEqual(json.loads(json.dumps(draft(prof))), bundle)  # still deterministic
        glob = binding['when']['path']
        self.assertEqual(self.form('card[cvc]=999', path='/v1/payment.json', path_glob=glob)['body'], 'card[cvc]=123')
        for nearby in ('/v1/payment.json/extra', '/v1/payments', '/v1/payment/json'):
            with self.subTest(path=nearby):
                state = self.form('card[cvc]=999', path=nearby, path_glob=glob)
                self.assertEqual((state['body'], state['reveals']), ('card[cvc]=999', []))
        self.assertEqual(adapter_draft._dotless('/a..b/c.d.*.e'), '/a*b/c*d*e')

    def test_templates_use_only_constructs_seen_in_proven_functions(self):
        for name in ('reveal.star', 'capture.star', 'encrypt.star'):
            text = (TEMPLATE.parent / name).read_text(encoding='utf-8')
            for construct in ('.isdigit(', '.lstrip(', '.endswith(', '.elems(', '.rstrip(', '.isascii('):
                self.assertNotIn(construct, text, (name, construct))
            self.assertIsNone(re.search(r'\[[^\]]*\]\s*\*\s*[\w(]', text), name)  # no list repetition

    def test_one_trailing_slash_is_the_same_route(self):
        for path, glob in (('/v1/checkouts/abc/', '/v1/checkouts/*'), ('/v1/checkouts/abc', '/v1/checkouts/*/'),
                           ('/v1/tokens/', '/v1/tokens'), ('/', '/')):
            with self.subTest(path=path, glob=glob):
                state = self.form('card[cvc]=999', path=path, path_glob=glob)
                self.assertEqual(state['body'], 'card[cvc]=123')
        # A bare collection path is not the item route: without its ID the glob has one segment too many.
        for path, glob in (('/v1/checkouts/abc/logs/', '/v1/checkouts/*'), ('/v1/checkouts/', '/v1/checkouts/*'),
                           ('/v1/tokens', '/')):
            with self.subTest(path=path, glob=glob):
                state = self.form('card[cvc]=999', path=path, path_glob=glob)
                self.assertEqual((state['body'], state['reveals']), ('card[cvc]=999', []))

    def test_failures_use_stable_codes(self):
        with self.assertRaisesRegex(StarlarkFail, 'ALIAS_UNAVAILABLE'):
            run_function(self.source, {'url': '/v1/checkouts/a', 'headers': {'Content-Type': 'application/x-www-form-urlencoded'},
                                       'body': 'card[cvc]=555'}, {'content_type': 'form', 'cvc_fields': '["card[cvc]"]'})
        for result in ([], [None], ['']):
            with self.assertRaisesRegex(StarlarkFail, '^GENERIC_REVEAL_UNAVAILABLE$'):
                run_function(self.source, {'url': '/a', 'headers': {'Content-Type': 'application/x-www-form-urlencoded'},
                                           'body': 'c=999'}, {'content_type': 'form', 'cvc_fields': '["c"]'},
                             reveal_override=lambda values, r=result: r)
        for inputs in ({'content_type': 'xml'}, {}, {'content_type': 'form', 'pan_fields': '{"a":1}'},
                       {'content_type': 'form', 'pan_fields': '[1]'}):
            with self.subTest(inputs=inputs), self.assertRaisesRegex(StarlarkFail, '^GENERIC_REVEAL_BAD_CONFIG$'):
                run_function(self.source, {'url': '/a', 'headers': {'Content-Type': 'application/x-www-form-urlencoded'},
                                           'body': 'p=4242424242424242'}, inputs)

    def test_json_reveal(self):
        config = {'content_type': 'json', 'pan_fields': '[["card","number"],["missing","pan"],["list",5]]',
                  'cvc_fields': '[["card","cvc"]]'}
        body = '{"card": {"number": "4242 4242 4242 4242", "cvc": "999", "exp": "03/30"}, "list": [], "n": 1.5}'
        state = run_function(self.source, {'url': '/pay', 'headers': {'Content-Type': 'application/vnd.api+json'},
                                           'body': body}, config)
        self.assertEqual(json.loads(state['body']), {'card': {'number': '4111111111111111', 'cvc': '123', 'exp': '03/30'},
                                                     'list': [], 'n': 1.5})
        state = run_function(self.source, {'url': '/pay', 'headers': {'Content-Type': 'application/json'},
                                           'body': '{"card": {"number": 4242424242424242, "cvc": true}}'}, config)
        self.assertEqual(json.loads(state['body']), {'card': {'number': 4111111111111111, 'cvc': True}})
        self.assertEqual(state['reveals'], ['4242424242424242'])
        state = run_function(self.source, {'url': '/pay', 'headers': {'Content-Type': 'application/json'},
                                           'body': '{"card": {"number": "4242-4242-4242-4242"}}'}, config)
        self.assertEqual(json.loads(state['body']), {'card': {'number': '4111111111111111'}})
        for body in ('{"card": {"number": "4242 abc"}}', '"text"', 'not json', '{"card": "4242"}'):
            with self.subTest(body=body):
                state = run_function(self.source, {'url': '/pay', 'headers': {'Content-Type': 'application/json'},
                                                   'body': body}, config)
                self.assertEqual((state['body'], state['reveals']), (body, []))


if __name__ == '__main__':
    unittest.main()
