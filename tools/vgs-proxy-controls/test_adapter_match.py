"""Recognizing an existing adapter for a checkout. Pure functions with synthetic rows; offline."""
import copy
import unittest

from adapter_match import AMBIGUOUS, binding_matches, existing_adapter, matching_adapters, path_matches


def card(host='pay.example', method='POST', path='/v1/checkouts/abc123'):
    return {'entry': 3, 'host': host, 'method': method, 'path': path, 'pathPattern': 'ignored', 'fields': []}


def binding(bid, adapter='ADone', host='pay.example', method='POST', path='/v1/checkouts/*', enabled=True, **extra):
    when = {'host': host, 'path': path, **({'method': method} if method is not None else {})}
    return {'id': bid, 'attributes': {'adapter': adapter, 'adapter_version': 1, 'enabled': enabled, 'when': when,
                                      'functions': [{'id': 'FNx', 'inputs': {}}], **extra}}


def adapter(aid='ADone', name='one-reveal', owner='tenant'):
    return {'id': aid, 'attributes': {'name': name, 'owner': owner}}


class ExistingAdapterTests(unittest.TestCase):
    def test_full_match_returns_the_adapter_and_its_bindings(self):
        requests = [card(), card(path='/v1/tokens', method='post')]
        bindings = [binding('AX1'), binding('AX2', path='/v1/tokens/'), binding('AX3', path='/v1/other')]
        self.assertEqual(existing_adapter(requests, bindings, [adapter()]),
                         {'adapterId': 'ADone', 'adapterName': 'one-reveal', 'owner': 'tenant',
                          'bindingIds': ['AX1', 'AX2']})

    def test_partial_coverage_is_no_match(self):
        requests = [card(), card(host='other.example')]
        self.assertIsNone(existing_adapter(requests, [binding('AX1')], [adapter()]))

    def test_disabled_and_not_enabled_bindings_never_count(self):
        for enabled in (False, None, 'true', 1):
            with self.subTest(enabled=enabled):
                self.assertIsNone(existing_adapter([card()], [binding('AX1', enabled=enabled)], [adapter()]))

    def test_method_must_match_and_be_present(self):
        self.assertIsNone(existing_adapter([card(method='PUT')], [binding('AX1')], [adapter()]))
        self.assertIsNone(existing_adapter([card()], [binding('AX1', method=None)], [adapter()]))
        self.assertIsNone(existing_adapter([card()], [binding('AX1', method='')], [adapter()]))
        self.assertIsNotNone(existing_adapter([card(method='post')], [binding('AX1', method='Post')], [adapter()]))

    def test_host_rules(self):
        self.assertIsNotNone(existing_adapter([card(host='PAY.example.')], [binding('AX1')], [adapter()]))
        self.assertIsNone(existing_adapter([card()], [binding('AX1', host='*.example')], [adapter()]))
        self.assertIsNone(existing_adapter([card()], [binding('AX1', host='api.pay.example')], [adapter()]))

    def test_glob_stays_within_one_segment(self):
        self.assertTrue(path_matches('/v1/checkouts/*', '/v1/checkouts/abc'))
        self.assertTrue(path_matches('/v1/*/confirm', '/v1/pi_123/confirm'))
        self.assertTrue(path_matches('/*/v2/checkout/proceed', '/en_us/v2/checkout/proceed'))
        self.assertFalse(path_matches('/v1/checkouts/*', '/v1/checkouts/abc/logs'))
        self.assertFalse(path_matches('/v1/*', '/v1/a/b'))
        self.assertFalse(path_matches('/v1/checkouts/*', '/v1/checkouts'))
        self.assertIsNone(existing_adapter([card(path='/v1/checkouts/abc/payment')], [binding('AX1')], [adapter()]))

    def test_dotted_paths_and_dotless_globs(self):
        self.assertTrue(path_matches('/v1/payment*json', '/v1/payment.json'))
        self.assertTrue(path_matches('/checkoutshopper/securedfields/*/*/securedFields*html',
                                     '/checkoutshopper/securedfields/pk_1/5.2.0/securedFields.html'))
        self.assertTrue(path_matches('/v1/payment.json', '/v1/payment.json'))
        self.assertFalse(path_matches('/v1/payment*json', '/v1/payment.json/x'))
        self.assertFalse(path_matches('/v1/payment.json', '/v1/paymentXjson'))

    def test_trailing_slash_and_query(self):
        self.assertTrue(path_matches('/v1/tokens', '/v1/tokens/'))
        self.assertTrue(path_matches('/v1/tokens/', '/v1/tokens?x=1'))
        self.assertTrue(path_matches('/v1/tokens', 'https://pay.example/v1/tokens#f'))
        self.assertTrue(path_matches('/', '/'))
        self.assertFalse(path_matches('/', '/v1'))

    def test_adapter_referenced_by_name(self):
        result = existing_adapter([card()], [binding('AX1', adapter='one-reveal')], [adapter()])
        self.assertEqual((result['adapterId'], result['bindingIds']), ('ADone', ['AX1']))
        # A name two adapters share cannot be resolved, so that binding is skipped.
        twins = [adapter(), adapter('ADtwo', 'one-reveal', 'vgs')]
        self.assertIsNone(existing_adapter([card()], [binding('AX1', adapter='one-reveal')], twins))
        self.assertIsNone(existing_adapter([card()], [binding('AX1', adapter='ADmissing')], [adapter()]))

    def test_adapter_referenced_by_object(self):
        twins = [adapter(), adapter('ADtwo', 'one-reveal', 'vgs')]
        for reference, adapters, expected in (
                ({'id': 'ADone'}, [adapter()], 'ADone'),
                ({'id': 'ADone', 'name': 'ignored'}, [adapter()], 'ADone'),
                ({'id': '', 'name': 'one-reveal'}, [adapter()], 'ADone'),
                ({'name': 'one-reveal'}, [adapter()], 'ADone'),
                ({'name': 'one-reveal'}, twins, None),
                ({}, [adapter()], None),
                ({'id': 7, 'name': None}, [adapter()], None),
                (['ADone'], [adapter()], None),
                (42, [adapter()], None)):
            with self.subTest(reference=reference):
                result = existing_adapter([card()], [binding('AX1', adapter=reference)], adapters)
                self.assertEqual(result and result['adapterId'], expected)

    def test_two_adapters_are_ambiguous(self):
        adapters = [adapter(), adapter('ADtwo', 'two-reveal', 'vgs')]
        bindings = [binding('AX1'), binding('AX2', adapter='ADtwo', path='/v1/checkouts/*/')]
        self.assertEqual(existing_adapter([card()], bindings, adapters), AMBIGUOUS)
        names = [a['adapterName'] for a in matching_adapters([card()], bindings, adapters)]
        self.assertEqual(names, ['one-reveal', 'two-reveal'])
        # One adapter covering everything and another covering only part: not ambiguous.
        partial = bindings + [binding('AX3', path='/v1/tokens')]
        requests = [card(), card(path='/v1/tokens')]
        self.assertEqual(existing_adapter(requests, partial, adapters)['adapterId'], 'ADone')

    def test_malformed_rows_are_skipped(self):
        good = binding('AX1')
        bindings = [None, 'AX', {}, {'id': 7, 'attributes': good['attributes']}, {'id': 'AX9'},
                    {'id': 'AX8', 'attributes': {'enabled': True, 'adapter': 'ADone', 'when': 'POST /'}},
                    {'id': 'AX7', 'attributes': {'enabled': True, 'adapter': None, 'when': good['attributes']['when']}},
                    good]
        adapters = [None, {'id': None}, {'attributes': {'name': 'x'}}, {'id': 'ADbad', 'attributes': 'x'}, adapter()]
        self.assertEqual(existing_adapter([card()], bindings, adapters)['bindingIds'], ['AX1'])
        self.assertFalse(binding_matches(None, card()))
        self.assertFalse(binding_matches({'host': 'pay.example', 'method': 'POST', 'path': None}, card()))

    def test_empty_or_unusable_card_requests(self):
        for requests in (None, [], [card(path=None)], [card(), {'host': 'pay.example'}], [card(), 'x']):
            with self.subTest(requests=requests):
                self.assertIsNone(existing_adapter(requests, [binding('AX1')], [adapter()]))
        self.assertIsNone(existing_adapter([card()], None, None))
        self.assertIsNone(existing_adapter([card()], [], [adapter()]))

    def test_inputs_are_not_modified(self):
        requests, bindings, adapters = [card()], [binding('AX1')], [adapter()]
        before = copy.deepcopy((requests, bindings, adapters))
        existing_adapter(requests, bindings, adapters)
        self.assertEqual((requests, bindings, adapters), before)


if __name__ == '__main__':
    unittest.main()
