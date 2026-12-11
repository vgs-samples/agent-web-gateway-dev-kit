"""Checkout frame profiles from synthetic captures. Offline; no HAR files are read or written."""
import base64
import json
import os
import unittest
from urllib.parse import quote

from checkout_profile import build_profile, classify_field

PAN = '4111111111111111'           # public test card
PAN2 = '9400000000000004'          # fake second stand-in
CVC, CVC2 = '873', '2468'          # fake
STANDINS = {'card_number': [PAN, PAN2], 'card_cvc': [CVC, CVC2]}
SHOP = 'https://shop.example'
PSP = 'https://payments.unknown-psp.invalid'


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def jwe():
    header = b64url(json.dumps({'alg': 'RSA-OAEP-256', 'enc': 'A256GCM'}).encode())
    return '.'.join([header] + [b64url(os.urandom(n)) for n in (256, 12, 48, 16)])


def card_frame(origin=PSP, cross=True):
    return {'url': origin + '/hosted/card.html', 'origin': origin, 'parentOrigin': SHOP, 'parentUrl': SHOP + '/checkout',
            'crossOrigin': cross, 'name': 'card',
            'inputs': [{'tag': 'input', 'type': 'text', 'name': 'cardnumber', 'autocomplete': 'cc-number',
                        'placeholder': '4111 1111 1111 1111', 'inputmode': 'numeric', 'maxlength': '19'},
                       {'tag': 'input', 'type': 'text', 'name': 'exp-date', 'placeholder': 'MM / YY'},
                       {'tag': 'input', 'type': 'text', 'id': 'cvc', 'aria-label': 'Security code'},
                       {'tag': 'input', 'type': 'hidden', 'name': 'csrf'}]}


def main_frame():
    return {'url': SHOP + '/checkout', 'origin': SHOP, 'parentOrigin': None, 'crossOrigin': False, 'name': '',
            'inputs': [{'tag': 'input', 'type': 'email', 'name': 'email', 'autocomplete': 'email'}]}


def entry(url, method='POST', body=None, mime='application/json', status=200, response=None, frame=PSP + '/hosted/card.html',
          resource='fetch', headers=None, encoding=None):
    request = {'method': method, 'url': url, 'headers': [{'name': 'Content-Type', 'value': mime}] + (headers or []),
               'queryString': [], 'bodySize': len(body) if body is not None else 0}
    if body is not None:
        request['postData'] = {'mimeType': mime, 'text': body}
        if encoding: request['postData']['_encoding'] = encoding
    content = {'mimeType': 'application/json', 'size': 0}
    if response is not None: content['text'] = response
    return {'request': request, 'response': {'status': status, 'headers': [], 'content': content},
            '_requestId': 'REQ' + os.urandom(16).hex(), '_resourceType': resource, '_frameUrl': frame,
            '_frameParentUrl': SHOP + '/checkout' if frame and not frame.startswith(SHOP) else None,
            '_frameIsMain': bool(frame and frame.startswith(SHOP))}


def log(entries, frames=None):
    meta = {'testUrl': SHOP + '/checkout?cart=secret', 'omittedRequests': 0, 'bodyErrors': 0, 'incompleteEntries': 0}
    if frames is not None: meta['frames'] = frames
    return {'version': '1.2', 'entries': [entry(SHOP + '/checkout', 'GET', mime='text/html', frame=SHOP + '/checkout',
                                                resource='document')] + entries, '_capture': meta}


class ProfileTests(unittest.TestCase):
    def profile(self, entries, frames=(), standins=STANDINS):
        result = build_profile(log(entries, list(frames) if frames is not None else None), standins)
        dumped = json.dumps(result)
        for value in (PAN, PAN2, CVC2, 'secret', 'synthetic-cookie'):
            self.assertNotIn(value, dumped)
        self.assertNotRegex(dumped, r'(?<![A-Za-z0-9])873(?![A-Za-z0-9])')
        return result

    def test_exact_form_field_is_default_swap(self):
        p = self.profile([entry(PSP + '/v1/tokens', body=f'cardNumber={PAN}&cvc={CVC}&name=Pat',
                                mime='application/x-www-form-urlencoded')], [main_frame(), card_frame()])
        self.assertEqual(p['style'], 'default-swap')
        self.assertEqual(p['confidence'], 'high')
        fields = p['cardRequests'][0]['fields']
        self.assertIn({'role': 'card_number', 'location': 'form', 'path': 'cardNumber', 'form': 'exact'}, fields)
        self.assertIn({'role': 'card_cvc', 'location': 'form', 'path': 'cvc', 'form': 'exact'}, fields)
        self.assertEqual(p['cardRequests'][0]['entry'], 1)
        self.assertEqual(p['cardRequests'][0]['contentType'], 'application/x-www-form-urlencoded')

    def test_exact_json_field(self):
        p = self.profile([entry(PSP + '/v1/orders/8f3a9c2e7b1d4f60a5e2/pay',
                                body=json.dumps({'card': {'number': PAN, 'cvc': CVC}, 'amount': 1250}))])
        self.assertEqual(p['style'], 'default-swap')
        request = p['cardRequests'][0]
        self.assertEqual(request['pathPattern'], '/v1/orders/*/pay')
        self.assertIn({'role': 'card_number', 'location': 'json', 'path': '$.card.number', 'form': 'exact'}, request['fields'])

    def test_json_number_value(self):
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'pan': int(PAN)}))])
        self.assertEqual(p['cardRequests'][0]['fields'][0]['form'], 'exact')

    def test_spaced_pan_is_reveal(self):
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'card': '4111 1111 1111 1111'}))])
        self.assertEqual(p['style'], 'reveal')
        self.assertEqual(p['cardRequests'][0]['fields'][0]['form'], 'spaced')

    def test_embedded_pan_is_reveal(self):
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'track': f'B{PAN}^PAT/X^3010'}))])
        self.assertEqual(p['style'], 'reveal')
        self.assertEqual(p['cardRequests'][0]['fields'][0]['form'], 'embedded')

    def test_json_in_string_field(self):
        inner = json.dumps({'card': {'number': PAN, 'cvc': CVC}})
        p = self.profile([entry(PSP + '/pay', body='payload=' + quote(inner), mime='application/x-www-form-urlencoded')])
        self.assertEqual(p['style'], 'reveal')
        self.assertIn({'role': 'card_number', 'location': 'form', 'path': 'payload > $.card.number', 'form': 'json-in-string'},
                      p['cardRequests'][0]['fields'])

    def test_base64_wrapped_card(self):
        blob = base64.b64encode(json.dumps({'number': PAN}).encode()).decode()
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'blob': blob}))])
        self.assertEqual(p['cardRequests'][0]['fields'][0], {'role': 'card_number', 'location': 'json', 'path': '$.blob > $.number',
                                                             'form': 'base64'})

    def test_base64_encoded_body(self):
        body = base64.b64encode(f'cardNumber={PAN}'.encode()).decode()
        p = self.profile([entry(PSP + '/pay', body=body, mime='application/x-www-form-urlencoded', encoding='base64')])
        self.assertEqual(p['style'], 'default-swap')

    def test_query_and_header(self):
        e = entry(PSP + f'/pay?pan={PAN}', 'GET', headers=[{'name': 'X-Card', 'value': PAN},
                                                           {'name': 'Cookie', 'value': 'id=synthetic-cookie'}])
        e['request']['queryString'] = [{'name': 'pan', 'value': PAN}]
        p = self.profile([e])
        locations = {(f['location'], f['path']) for f in p['cardRequests'][0]['fields']}
        self.assertEqual(locations, {('query', 'pan'), ('header', 'x-card')})
        self.assertEqual(p['style'], 'reveal')
        self.assertEqual(p['confidence'], 'low')

    def test_encrypted_with_key_fetch(self):
        key = json.dumps({'keys': [{'kty': 'RSA', 'n': b64url(os.urandom(256)), 'e': 'AQAB'}]})
        p = self.profile([entry(PSP + '/v1/keys', 'GET', response=key),
                          entry(PSP + '/v1/payments', body=json.dumps({'paymentMethod': {'encryptedCard': jwe()}}))],
                         [main_frame(), card_frame()])
        self.assertEqual(p['style'], 'encrypt-capture')
        self.assertEqual(p['confidence'], 'high')
        self.assertTrue(p['encryption']['suspected'])
        self.assertEqual(p['encryption']['keySources'], [{'entry': 1, 'host': 'payments.unknown-psp.invalid',
                                                          'path': '/v1/keys', 'kind': 'jwk'}])
        self.assertEqual(p['encryption']['ciphertextFields'][0]['fieldPath'], '$.paymentMethod.encryptedCard')
        self.assertEqual(p['encryption']['ciphertextFields'][0]['shape'], 'jwe')
        self.assertEqual(p['cardRequests'], [])

    def test_high_entropy_without_card_frame_or_key_is_ignored(self):
        token = b64url(os.urandom(96))
        p = self.profile([entry(SHOP + '/analytics', body=json.dumps({'t': token}), frame=SHOP + '/checkout')])
        self.assertEqual(p['style'], 'no-card-traffic')
        self.assertFalse(p['encryption']['suspected'])

    def test_no_card_traffic(self):
        p = self.profile([entry(SHOP + '/cart', 'GET', frame=SHOP + '/checkout')], [main_frame()])
        self.assertEqual(p['style'], 'no-card-traffic')
        self.assertEqual(p['cardRequests'], [])
        self.assertEqual(p['frames'], [])
        self.assertEqual(p['page'], {'host': 'shop.example'})

    def test_reveal_refused(self):
        refusal = json.dumps({'error': 'reveal_refused', 'reason': 'session_host_not_allowed', 'host': 'x'})
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'pan': PAN}), status=403, response=refusal)])
        self.assertEqual(p['cardRequests'][0]['refusal'], 'session_host_not_allowed')
        self.assertEqual(p['cardRequests'][0]['status'], 403)
        self.assertEqual(p['confidence'], 'medium')
        self.assertTrue(any('refused' in line for line in p['evidence']))

    def test_multi_card_standins(self):
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'pan': PAN2, 'cvv': CVC2}))])
        self.assertEqual({f['role'] for f in p['cardRequests'][0]['fields']}, {'card_number', 'card_cvc'})

    def test_unknown_provider_cross_origin_frame(self):
        p = self.profile([entry(PSP + '/api/charge', body=json.dumps({'card': {'number': PAN}}))], [main_frame(), card_frame()])
        self.assertEqual(p['provider'], {'name': None, 'example': None})
        self.assertEqual(len(p['frames']), 1)
        frame = p['frames'][0]
        self.assertEqual(frame['origin'], PSP)
        self.assertTrue(frame['crossOrigin'])
        roles = {f['role']: f for f in frame['cardFields']}
        self.assertEqual(set(roles), {'card_number', 'card_expiry', 'card_cvc'})
        self.assertEqual(roles['card_number']['selector'], 'input[name="cardnumber"]')
        self.assertIn('autocomplete=cc-number', roles['card_number']['hints'])
        self.assertEqual(roles['card_cvc']['selector'], 'input[id="cvc"]')
        self.assertEqual(p['cardRequests'][0]['frameOrigin'], PSP)

    def test_card_requests_say_whether_their_frame_has_card_fields(self):
        p = self.profile([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN})),
                          entry('https://replay.invalid/collect', body=json.dumps({'field': PAN}), frame=SHOP + '/checkout'),
                          entry('https://other.invalid/x', body=json.dumps({'pan': PAN}), frame='https://unknown.invalid/f')],
                         [main_frame(), card_frame()])
        rows = {r['host']: r for r in p['cardRequests']}
        self.assertEqual((rows['payments.unknown-psp.invalid']['frameHasCardFields'], rows['payments.unknown-psp.invalid']['frameIsMain']), (True, False))
        self.assertEqual((rows['replay.invalid']['frameHasCardFields'], rows['replay.invalid']['frameIsMain']), (False, True))
        self.assertIsNone(rows['other.invalid']['frameHasCardFields'], 'a frame missing from the inventory is unknown')
        q = build_profile(log([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN}))], frames=None), STANDINS)
        self.assertIsNone(q['cardRequests'][0]['frameHasCardFields'], 'no inventory: unknown')
        self.assertIs(q['cardRequests'][0]['frameIsMain'], False, 'taken from the entry when it says so')

    def test_cvc_only_matches_need_a_card_number_on_the_same_host(self):
        p = self.profile([entry(PSP + '/pay', body=json.dumps({'pan': PAN, 'cvc': CVC})),
                          entry('https://shop.example/cart', body=json.dumps({'quantity': CVC}), frame=SHOP + '/checkout')])
        self.assertEqual([r['host'] for r in p['cardRequests']], ['payments.unknown-psp.invalid'])
        self.assertTrue(any('security-code match' in line for line in p['evidence']))
        self.assertNotIn('shop.example', ' '.join(p['evidence']))
        only_cvc = build_profile(log([entry(PSP + '/pay', body=json.dumps({'cvc': CVC}))]), {'card_cvc': [CVC]})
        self.assertEqual(len(only_cvc['cardRequests']), 1, 'kept when the session has no card-number stand-in')
        self.assertEqual(only_cvc['confidence'], 'low')
        dropped = build_profile(log([entry(PSP + '/pay', body=json.dumps({'cvc': CVC}))]), STANDINS)
        self.assertEqual(dropped['cardRequests'], [])
        self.assertEqual(dropped['style'], 'no-card-traffic')

    def frame(self, url, parent, inputs=()):
        return {'url': url, 'origin': url.split('/', 3)[0] + '//' + url.split('/', 3)[2], 'parentUrl': parent,
                'parentOrigin': parent and parent.split('/', 3)[0] + '//' + parent.split('/', 3)[2],
                'crossOrigin': not url.startswith(SHOP), 'name': '', 'inputs': list(inputs)}

    def relation(self, sender, frames):
        p = build_profile(log([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN}), frame=sender)], frames), STANDINS)
        return p['cardRequests'][0]['frameCardRelation']

    def test_frame_card_relation(self):
        fields = [{'tag': 'input', 'autocomplete': 'cc-number'}]
        page = self.frame(SHOP + '/checkout', None)
        card = self.frame(PSP + '/hosted/card.html', SHOP + '/checkout', fields)
        controller = self.frame(PSP + '/hosted/controller.html', SHOP + '/checkout')
        widget = self.frame('https://widget.invalid/chat', SHOP + '/checkout')
        nested = self.frame(PSP + '/hosted/inner.html', PSP + '/hosted/outer.html', fields)
        outer = self.frame(PSP + '/hosted/outer.html', SHOP + '/checkout')
        local_fields = self.frame(SHOP + '/pay/fields', SHOP + '/checkout', fields)
        self.assertEqual(self.relation(PSP + '/hosted/card.html', [page, card, controller]), 'self')
        self.assertEqual(self.relation(PSP + '/hosted/controller.html', [page, card, controller]), 'same-origin')
        self.assertEqual(self.relation(SHOP + '/checkout', [page, card, controller]), 'ancestor')
        self.assertEqual(self.relation(SHOP + '/checkout', [page, outer, nested]), 'ancestor', 'grandparent of the card frame')
        self.assertEqual(self.relation('https://widget.invalid/chat', [page, card, widget]), 'none')
        # An ancestor of a SAME-origin card frame could read the fields itself: not accepted as a relation.
        self.assertEqual(self.relation(SHOP + '/checkout', [page, local_fields]), 'none')
        page_with_fields = self.frame(SHOP + '/checkout', None, fields)
        self.assertEqual(self.relation(SHOP + '/checkout', [page_with_fields, local_fields]), 'self')
        self.assertIsNone(self.relation('https://unknown.invalid/x', [page, card]), 'sender missing from the inventory')
        p = build_profile(log([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN}))], frames=None), STANDINS)
        self.assertIsNone(p['cardRequests'][0]['frameCardRelation'], 'no inventory')
        self.assertIs(p['cardRequests'][0]['frameHasCardFields'], None, 'the older flag is unchanged')

    def test_known_trackers_are_flagged(self):
        p = self.profile([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN})),
                          entry('https://www.google-analytics.com/g/collect', body=json.dumps({'ep': PAN})),
                          entry('https://notsentry.io/x', body=json.dumps({'pan': PAN}))])
        rows = {r['host']: r['knownTracker'] for r in p['cardRequests']}
        self.assertEqual(rows, {'payments.unknown-psp.invalid': False, 'www.google-analytics.com': True, 'notsentry.io': False})
        lines = [line for line in p['evidence'] if 'known analytics' in line]
        self.assertEqual(len(lines), 1)
        self.assertIn('www.google-analytics.com', lines[0])

    def test_keys_and_tokens_next_to_the_plain_card_are_not_ciphertext(self):
        publishable = 'pk_test_' + b64url(os.urandom(80))
        random_blob = b64url(os.urandom(96))
        p = self.profile([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN, 'key': publishable, 'nonce': random_blob}))],
                         [main_frame(), card_frame()])
        self.assertFalse(p['encryption']['suspected'])
        self.assertEqual(p['style'], 'default-swap')
        # Token shapes are never ciphertext, even without the plain card in the same request.
        header = b64url(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())
        jws = '.'.join([header, b64url(os.urandom(64)), b64url(os.urandom(32))])
        captcha = 'P0_eyJ' + b64url(os.urandom(200))
        q = self.profile([entry(PSP + '/v1/session', body=json.dumps({'key': 'pk_live_' + b64url(os.urandom(80)),
                                                                     'auth': jws, 'captcha': captcha}))],
                         [main_frame(), card_frame()])
        self.assertFalse(q['encryption']['suspected'])
        # Ciphertext in a different request than the plain card still counts.
        r = self.profile([entry(PSP + '/v1/tokens', body=json.dumps({'pan': PAN})),
                          entry('https://other-psp.invalid/v1/pay', body=json.dumps({'encryptedCard': jwe()}))],
                         [main_frame(), card_frame()])
        self.assertTrue(r['encryption']['suspected'])
        self.assertEqual(r['encryption']['ciphertextFields'][0]['host'], 'other-psp.invalid')

    def test_a_card_that_is_not_the_stand_in_is_reported_without_its_value(self):
        other = '5555555555554444'  # Public test card, not a stand-in of this session.
        p = self.profile([entry(PSP + '/v1/tokens', body=json.dumps({'card': {'cardNumber': other}})),
                          entry('https://shop.example/order/' + '5555-5555-5555-4444' + '/x', 'GET', frame=SHOP + '/checkout')],
                         [main_frame(), card_frame()])
        self.assertEqual(p['style'], 'no-card-traffic', 'diagnosis only: the style is unchanged')
        rows = p['cardLikeWithoutStandin']
        self.assertEqual(rows[0], {'entry': 1, 'host': 'payments.unknown-psp.invalid', 'method': 'POST',
                                   'path': '/v1/tokens', 'frameCardRelation': 'self'})
        self.assertEqual(rows[1]['path'], '/order/*/x', 'a card-shaped path segment is masked')
        text = json.dumps(p)
        self.assertNotIn(other, text)
        self.assertNotIn('5555-5555', text)

    def test_card_like_scan_ignores_stand_ins_timestamps_order_and_phone_numbers_tokens_and_trackers(self):
        p = self.profile([
            entry(PSP + '/pay', body=json.dumps({'pan': PAN})),                                  # the stand-in itself
            entry(SHOP + '/events', body=json.dumps({'ts': 1733800000000, 'order': '4111111111111112',
                                                       'phone': '+1 415 555 0100', 'ref': '7992739871300'})),
            entry(SHOP + '/session', body=json.dumps({'key': 'pk_test_5555555555554444abcdef'})),
            entry('https://www.google-analytics.com/collect', body=json.dumps({'cardNumber': '5555555555554444'}))])
        self.assertEqual(p['cardLikeWithoutStandin'], [])
        self.assertEqual(p['style'], 'default-swap')

    def test_card_like_keeps_five_card_named_first(self):
        numbers = ['5555555555554444', '378282246310005', '6011111111111117', '4012888888881881', '5105105105105100',
                   '2223003122003222', '3566002020360505']
        entries = [entry(SHOP + f'/r{i}', body=json.dumps({'note': n}), frame=SHOP + '/checkout') for i, n in enumerate(numbers[:5])]
        entries += [entry(PSP + '/v1/tokens', body=json.dumps({'cardNumber': numbers[5]})),
                    entry(PSP + '/v1/cards', body=f'card_number={numbers[6]}', mime='application/x-www-form-urlencoded')]
        p = self.profile(entries, [main_frame(), card_frame()])
        rows = p['cardLikeWithoutStandin']
        self.assertEqual(len(rows), 5)
        self.assertEqual([r['path'] for r in rows[:2]], ['/v1/tokens', '/v1/cards'], 'card-named fields from card frames first')
        for n in numbers: self.assertNotIn(n, json.dumps(p))

    def test_known_provider(self):
        p = self.profile([entry('https://api.stripe.com/v1/tokens', body=f'card[number]={PAN}',
                                mime='application/x-www-form-urlencoded', frame='https://js.stripe.com/v3/elements-inner-card.html')])
        self.assertEqual(p['provider'], {'name': 'stripe', 'example': 'examples/adapters/stripe'})

    def test_missing_inventory_and_gaps_are_limits(self):
        data = log([entry(PSP + '/pay', body=None)], frames=None)
        data['entries'][1]['request']['bodySize'] = 120
        data['_capture'].update(excludedRequests=3, bodyErrors=1)
        p = build_profile(data, STANDINS)
        text = ' '.join(p['limits'])
        self.assertIn('no frame inventory', text)
        self.assertIn('excluded', text)
        self.assertIn('unavailable', text)
        self.assertEqual(p['confidence'], 'low')

    def test_malformed_input_does_not_raise(self):
        deep = 'x'
        for _ in range(200): deep = {'a': deep}
        for data in ({}, {'entries': [None, 'x', {}]}, {'entries': [{'request': {'postData': {'text': '%%%', '_encoding': 'base64'}}}]},
                     log([entry(PSP + '/pay', body=json.dumps(deep))])):
            p = build_profile(data, {'card_number': [PAN]})
            self.assertEqual(p['version'], 1)
            json.dumps(p)
        self.assertIn('No stand-in', ' '.join(build_profile(log([]), {})['limits']))

    def test_output_never_contains_values(self):
        cases = [
            [entry(PSP + '/pay', body=f'cardNumber={PAN}&cvc={CVC}', mime='application/x-www-form-urlencoded')],
            [entry(PSP + f'/pay/{PAN}', body=json.dumps({'card': '4111 1111 1111 1111', 'cvc': CVC}))],
            [entry(PSP + '/pay', 'GET', headers=[{'name': 'Authorization', 'value': 'Bearer secret'}])],
        ]
        for entries in cases:
            p = self.profile(entries, [main_frame(), card_frame()])
            self.assertNotIn('4111 1111', json.dumps(p))


class ClassifyTests(unittest.TestCase):
    def test_roles(self):
        cases = [
            ({'autocomplete': 'billing cc-number'}, 'card_number'),
            ({'autocomplete': 'cc-csc'}, 'card_cvc'),
            ({'autocomplete': 'cc-exp-month'}, 'card_expiry'),
            ({'autocomplete': 'cc-name'}, 'card_holder'),
            ({'name': 'cardnumber'}, 'card_number'),
            ({'data': {'data-fieldtype': 'encryptedCardNumber'}}, 'card_number'),
            ({'data': {'data-fieldtype': 'encryptedSecurityCode'}}, 'card_cvc'),
            ({'id': 'card_cvv'}, 'card_cvc'),
            ({'aria-label': 'Expiration date'}, 'card_expiry'),
            ({'placeholder': 'MM/YY'}, 'card_expiry'),
            ({'placeholder': '1234 1234 1234 1234'}, 'card_number'),
            ({'name': 'pan'}, 'card_number'),
            ({'name': 'card-holder-name'}, 'card_holder'),
            ({'name': 'email', 'autocomplete': 'email'}, None),
            ({'name': 'cardnumber', 'type': 'hidden'}, None),
            ({'name': 'company'}, None),
            ({'name': 'span'}, None),
            ('not a dict', None),
        ]
        for attrs, role in cases:
            self.assertEqual(classify_field(attrs), role, attrs)


if __name__ == '__main__':
    unittest.main()
