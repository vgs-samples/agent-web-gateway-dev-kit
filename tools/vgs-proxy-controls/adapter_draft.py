"""Draft an adapter bundle from a checkout frame profile.

`draft(profile)` is pure: no network, no files written, no gateway calls. The caller
reviews and persists the bundle; deployment is a separate, guarded step.

The bundle's `spec` uses the site-check adapter format (tools/sitecheck/awg_sitecheck/
adapters.py). Every binding starts disabled and every destination is `guarded`.
Merchant field mappings live in the binding's constant inputs; the reveal source is
the same generic template for every provider.
"""
import hashlib
import json
import re
from pathlib import Path

BUNDLE_VERSION = 1
TEMPLATE = Path(__file__).resolve().parent / 'adapter_templates' / 'reveal.star'
STYLES = ('default-swap', 'reveal', 'encrypt-capture', 'no-card-traffic')

# Documented limits (docs/reference/developer-guide.md, "Errors and limits").
MAX_SOURCE_BYTES = 256 * 1024
MAX_INPUTS = 32
MAX_BINDINGS = 100
MAX_DESTINATIONS = 1000
MAX_SESSION_HOSTS = 20

REVEAL_INPUTS = [{'name': 'content_type', 'required': True}, {'name': 'pan_fields', 'required': False},
                 {'name': 'cvc_fields', 'required': False}, {'name': 'path_glob', 'required': False}]
ROLE_INPUT = {'card_number': 'pan_fields', 'card_cvc': 'cvc_fields'}
SUPPORTED_FORMS = {'exact', 'spaced'}

# Fake stand-ins and the public VGS test card, as in examples/adapters/testing/harness.mjs.
STANDIN = {'card_number': '4242424242424242', 'card_cvc': '999'}
REAL = {'card_number': '4111111111111111', 'card_cvc': '123'}

HOST = re.compile(r'^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$')
METHOD = re.compile(r'^[A-Z]{3,10}$')
PATH_GLOB = re.compile(r'^/[A-Za-z0-9._~!$&\'()*+,;=:@%/-]*$')
JSON_SEGMENT = re.compile(r'\.([A-Za-z0-9_-]+)|\[(\d+)\]|\[\'([^\'\\]+)\'\]|\["([^"\\]+)"\]')
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}$')


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _slug(text):
    return re.sub(r'-+', '-', re.sub(r'[^a-z0-9]+', '-', str(text).lower())).strip('-')[:48].strip('-')


def _compact(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False)


def _hosts(values):
    return sorted({h for h in values if isinstance(h, str) and HOST.match(h)})


def _card_requests(profile):
    return [r for r in profile.get('cardRequests') or [] if isinstance(r, dict)]


def _default_name(profile, style):
    provider = (profile.get('provider') or {}).get('name')
    hosts = [r.get('host') for r in _card_requests(profile)]
    base = next((_slug(v) for v in [provider, *sorted(h for h in hosts if isinstance(h, str)),
                                    (profile.get('page') or {}).get('host')] if v and _slug(v)), 'checkout')
    return base + '-reveal' if style == 'reveal' else base


def json_path_segments(path):
    """'$.card.number' or "$['card'].items[0]" -> ['card', 'number']; None when not a simple path."""
    if not isinstance(path, str) or not path.startswith('$') or len(path) < 2:
        return None
    segments, at = [], 1
    while at < len(path):
        m = JSON_SEGMENT.match(path, at)
        if not m:
            return None
        if m.group(2) is not None:
            segments.append(int(m.group(2)))
        else:
            segments.append(next(g for g in (m.group(1), m.group(3), m.group(4)) if g is not None))
        at = m.end()
    return segments


def _media_type(value):
    return str(value or '').split(';', 1)[0].strip().lower()


def _mode_for(content_type):
    media = _media_type(content_type)
    if media == 'application/x-www-form-urlencoded':
        return 'form'
    if media == 'application/json' or media.endswith('+json'):
        return 'json'
    return None


DOT_NOTE = ('Literal dots in route paths were replaced with "*" (for example /v1/payment.json became '
            '/v1/payment*json): a route failure around literal dots was observed '
            '(skills/vgs-checkout-adapter/references/provider-notes.md). The function\'s path_glob uses the same '
            'string, and "*" still stays within one path segment.')


def _dotless(glob):
    """The binding path with each literal dot as "*", repeated "*" collapsed."""
    return re.sub(r'\*+', '*', glob.replace('.', '*'))


def _concrete_path(glob, tail=''):
    return glob.replace('*', 'fixture') + tail


def _json_body(entries):
    """Build a JSON document holding each (segments, value), plus an unrelated field."""
    root = [] if entries and isinstance(entries[0][0][0], int) else {}
    for segments, value in entries:
        node = root
        for i, key in enumerate(segments):
            last = i == len(segments) - 1
            empty = None if last else ([] if isinstance(segments[i + 1], int) else {})
            if isinstance(key, int):
                if not isinstance(node, list):
                    break
                while len(node) <= key:
                    node.append({} if empty is None else empty.copy())
                if last:
                    node[key] = value
                elif not isinstance(node[key], (dict, list)):
                    node[key] = empty
            else:
                if not isinstance(node, dict):
                    break
                if last:
                    node[key] = value
                elif not isinstance(node.get(key), (dict, list)):
                    node[key] = empty
            if not last:
                node = node[key]
    if isinstance(root, dict):
        root.setdefault('note', 'a+b c&d')
    return root


def _fixtures(binding, fields):
    """Synthetic requests for one reveal binding. Fake stand-ins and the public test card only."""
    when, mode = binding['when'], binding['_mode']
    url = 'https://' + when['host'] + _concrete_path(when['path'])
    ctype = 'application/x-www-form-urlencoded' if mode == 'form' else 'application/json'
    reveals, written = [], {}

    def typed(role, form):
        standin = STANDIN[role]
        return ' '.join(standin[i:i + 4] for i in range(0, len(standin), 4)) if form == 'spaced' else standin

    if mode == 'form':
        pairs = []
        for role, name, form in fields:
            standin = STANDIN[role]
            pairs.append(_form_encode(name) + '=' + _form_encode(typed(role, form)))
            reveals.append(standin)
            written[name] = REAL[role]
        body = '&'.join(pairs + ['note=a%2Bb+c%26d'])
        plain_body = 'note=a%2Bb+c%26d'
    else:
        body = _compact(_json_body([(segs, typed(role, form)) for role, segs, form in fields]))
        for role, segs, _ in fields:
            reveals.append(STANDIN[role])
            written['$' + ''.join(f'[{s}]' if isinstance(s, int) else '.' + s for s in segs)] = REAL[role]
        plain_body = _compact({'note': 'a+b c&d'})
    inputs = {k: v['value'] for k, v in binding['inputs'].items()}
    request = {'method': when['method'], 'url': url, 'headers': {'Content-Type': ctype}, 'body': body}
    key = binding['key']
    out = [{'name': key + '-reveal', 'expect': 'reveal', 'binding': key, 'function': binding['function'], 'inputs': inputs, 'request': request,
            'expected': {'reveals': reveals, 'written': written}},
           {'name': key + '-other-content-type', 'expect': 'passthrough', 'binding': key, 'function': binding['function'], 'inputs': inputs,
            'request': {**request, 'headers': {'Content-Type': 'text/plain'}}},
           {'name': key + '-no-card-fields', 'expect': 'passthrough', 'binding': key, 'function': binding['function'], 'inputs': inputs,
            'request': {**request, 'body': plain_body}}]
    if '*' in when['path']:
        out.append({'name': key + '-nested-path', 'expect': 'passthrough', 'binding': key, 'function': binding['function'], 'inputs': inputs,
                    'request': {**request, 'url': 'https://' + when['host'] + _concrete_path(when['path'], '/logs')}})
    return out


def _form_encode(value):
    return ''.join(c if c.isalnum() or c in '-._~[]' else '+' if c == ' ' else ''.join(f'%{b:02X}' for b in c.encode())
                   for c in value)


def _plan_reveal(profile, unresolved, notes):
    """Group card requests by host/method/pathPattern into reveal bindings."""
    groups = {}
    for req in _card_requests(profile):
        host, method = str(req.get('host') or '').lower(), str(req.get('method') or '').upper()
        glob = req.get('pathPattern') or req.get('path') or ''
        ref = {'entry': req.get('entry'), 'host': req.get('host'), 'method': req.get('method'), 'pathPattern': glob}
        if req.get('refusal'):
            notes.append(f"Entry {req.get('entry')} on {host} was refused by VGS ({req['refusal']}); a binding does "
                         'not change reveal authorization. Check the session and host policy too.')
        problems = []
        if not HOST.match(host):
            problems.append('host is not an exact host name')
        if not METHOD.match(method):
            problems.append('method is not valid')
        if not PATH_GLOB.match(glob) or '?' in glob:
            problems.append('path pattern is not a plain path glob')
        elif '.' in glob:
            glob = _dotless(glob)
            if DOT_NOTE not in notes:
                notes.append(DOT_NOTE)
        mode = _mode_for(req.get('contentType'))
        fields = []
        for f in [f for f in req.get('fields') or [] if isinstance(f, dict)]:
            role, location, form = f.get('role'), f.get('location'), f.get('form') or 'exact'
            if role not in ROLE_INPUT:
                problems.append(f'unsupported field role {role!r}')
            elif form not in SUPPORTED_FORMS:
                problems.append(f'{role} at {f.get("path")!r} is {form}; the generic function reveals only exact or '
                                'space-separated stand-ins. Write a provider function for this shape')
            elif location == 'form' and mode == 'form' and isinstance(f.get('path'), str) and f['path'] \
                    and not f['path'].isascii():
                # reveal.star decodes only ASCII escapes in form names, so such a field would never match.
                problems.append(f'{role} is in the form field {_safe(f["path"], 80)!r}, whose name is not plain ASCII; '
                                'the generic function cannot match it. Write a provider function for this form')
            elif location == 'form' and mode == 'form' and isinstance(f.get('path'), str) and f['path']:
                fields.append((role, f['path'], form))
            elif location == 'json' and mode == 'json' and json_path_segments(f.get('path')):
                fields.append((role, tuple(json_path_segments(f['path'])), form))
            else:
                problems.append(f'{role} in {location} with content type {_media_type(req.get("contentType")) or "none"}'
                                ' is not handled by the generic function')
        key = (host, method, glob)
        group = groups.setdefault(key, {'mode': None, 'fields': [], 'refs': [], 'problems': []})
        if fields:
            if group['mode'] not in (None, mode):
                group['problems'].append('requests on this route use different content types')
            group['mode'] = group['mode'] or mode
        group['refs'].append(ref)
        group['problems'] += problems
        for field in fields:  # one entry per role and field; exact and spaced are both handled
            if field[:2] not in [g[:2] for g in group['fields']]:
                group['fields'].append(field)
    bindings = []
    for (host, method, glob), group in sorted(groups.items()):
        if not group['fields'] and not group['problems']:
            group['problems'].append('no card fields were reported on this route')
        if group['problems']:
            unresolved.append({'what': f'{method} {host}{glob}: no binding drafted. '
                                       + '; '.join(dict.fromkeys(group['problems'])) + '.',
                               'evidence': group['refs']})
            continue
        fields = sorted(group['fields'], key=lambda f: (f[0], _compact(f[1])))
        inputs = {'content_type': {'from': 'constant', 'value': group['mode']}}
        for role, input_name in ROLE_INPUT.items():
            paths = [list(p) if isinstance(p, tuple) else p for r, p, _ in fields if r == role]
            if paths:
                inputs[input_name] = {'from': 'constant', 'value': _compact(paths)}
        inputs['path_glob'] = {'from': 'constant', 'value': glob}
        bindings.append({'host': host, 'method': method, 'glob': glob, 'mode': group['mode'], 'inputs': inputs,
                         'fields': fields, 'refs': group['refs']})
    return bindings


TODO_MARKER = 'TODO(adapter-draft)'
TEMPLATES = TEMPLATE.parent
PEM_MARKERS = ('KEY_START = "-----BEGIN PUBLIC KEY-----"\nKEY_END = "-----END PUBLIC KEY-----"\n'
               'KEY_PREFIX = KEY_START + "\\n"\nKEY_SUFFIX = "\\n" + KEY_END\n'
               '# NOTE: a PEM inside JSON carries escaped newlines ("\\\\n"); adjust KEY_PREFIX/KEY_SUFFIX if so.')
KEY_HINTS = {'jwk': 'a JWK ({"kty": "RSA", "n": ...}); bind the JSON response or mark the object boundaries',
             'rsa-modulus': 'an RSA modulus, e.g. Adyen pages carry "10001|<hex>" between quotes',
             'pem': 'a PEM public key'}


def unresolved_sources(sources):
    """[{'file', 'line', 'what'}] for every line still carrying the TODO marker. Empty when complete.

    Deployment calls this on the files as they are on disk; a non-empty result means "do not deploy".
    """
    found = []
    for name in sorted(sources):
        text = sources[name]
        if not isinstance(text, str):
            found.append({'file': name, 'line': None, 'what': f'{name}: not a text source.'})
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if TODO_MARKER in line:
                detail = line.split(TODO_MARKER, 1)[1].strip(' :"\')')
                found.append({'file': name, 'line': number, 'what': f'{name}:{number}: {detail or "complete this"}'})
    return found


def _safe(text, limit=160):
    """Profile text for a Starlark comment or string: printable ASCII only, no `${`, bounded."""
    text = ''.join(c if ' ' <= c <= '~' else '?' for c in str(text))[:limit]
    return text.replace('${', '$ {').replace('@@', '@ @').replace(TODO_MARKER, 'TODO')


def _path_pattern(path):
    # Same rule as checkout_profile: ID-like segments become "*".
    def idlike(segment):
        return bool(re.fullmatch(r'\d{3,}', segment) or re.fullmatch(r'[0-9a-fA-F-]{16,}', segment)
                    or (len(segment) >= 16 and re.search(r'\d', segment)
                        and re.fullmatch(r'[A-Za-z0-9_.~=-]+', segment)))
    return '/'.join('*' if idlike(s) else s for s in (path or '/').split('/')) or '/'


def _field_key(segments):
    return '$' + ''.join(f'[{s}]' if isinstance(s, int) else '.' + s for s in segments)


def _suggest_role(name):
    low = name.lower()
    for role, words in (('cvc', ('cvc', 'cvv', 'csc', 'security')), ('expiryMonth', ('month',)),
                        ('expiryYear', ('year',)), ('number', ('number', 'pan', 'card'))):
        if any(w in low for w in words):
            return role
    return None


def _scaffold_fixtures(bindings, hosts):
    """One passthrough fixture per scaffold function, for the deploy step's dry runs.

    capture gets a response that is not a key response; encrypt gets a request on its route without
    ciphertext fields. Both scaffolds return such input unchanged before any TODO function is reached.
    """
    def first(function):
        return next((b for b in bindings if b['function'] == function), None)

    fallback = hosts[0] if hosts else 'payments.example'
    capture, encrypt = first('capture'), first('encrypt')
    encrypt_when = encrypt['when'] if encrypt else {'host': fallback, 'method': 'POST', 'path': '/'}
    return [
        {'name': (capture['key'] if capture else 'capture') + '-not-a-key-response', 'expect': 'passthrough',
         'function': 'capture', 'binding': capture['key'] if capture else None, 'inputs': {},
         'response': {'status': 200, 'headers': {'Content-Type': 'text/html'},
                      'body': '<!DOCTYPE html><html><body><p>No key on this page.</p></body></html>'}},
        {'name': (encrypt['key'] if encrypt else 'encrypt') + '-no-ciphertext', 'expect': 'passthrough',
         'function': 'encrypt', 'binding': encrypt['key'] if encrypt else None, 'inputs': {},
         'request': {'method': encrypt_when['method'],
                     'url': 'https://' + encrypt_when['host'] + _concrete_path(encrypt_when['path']),
                     'headers': {'Content-Type': 'application/json'}, 'body': _compact({'note': 'a+b c&d'})}},
    ]


def _scaffold_encrypt(profile, name, provider, card_hosts, bundle):
    """Fill the capture/encrypt scaffolds with what the profile establishes. Returns the hosts."""
    notes = bundle['notes']
    enc = profile.get('encryption') or {}
    keys = [k for k in enc.get('keySources') or [] if isinstance(k, dict)
            and HOST.match(str(k.get('host') or '').lower())]
    cipher = [c for c in enc.get('ciphertextFields') or [] if isinstance(c, dict)
              and HOST.match(str(c.get('host') or '').lower())]
    methods = {r.get('entry'): str(r.get('method') or '').upper() for r in _card_requests(profile)}
    kind = next((str(k.get('kind')) for k in keys if k.get('kind') in KEY_HINTS), 'unknown')

    key_lines = [f"#   entry {_safe(k.get('entry'))}  {_safe(k.get('host'))}  {_safe(k.get('path'))}  "
                 f"{_safe(k.get('kind'))}" for k in keys] or ['#   none observed']
    if kind == 'pem':
        markers = PEM_MARKERS
    else:
        hint = KEY_HINTS.get(kind, 'the key; no key material was recognised in the capture')
        markers = (f'# {TODO_MARKER}: set KEY_START and KEY_END to the text right before and after the key in the '
                   f'response above ({hint}).\nKEY_START = ""\nKEY_END = ""\nKEY_PREFIX = ""\nKEY_SUFFIX = ""')
    capture = (TEMPLATES / 'capture.star').read_text(encoding='utf-8')
    capture = (capture.replace('@@KEY_EVIDENCE@@', '\n'.join(key_lines))
               .replace('@@KEY_KIND@@', json.dumps(_safe(kind, 20))).replace('@@KEY_MARKERS@@', markers))
    if not keys:
        capture = capture.replace('def process(input, ctx):', f'# {TODO_MARKER}: no response carrying key material '
                                  'was recognised; find it and bind capture to it.\ndef process(input, ctx):', 1)

    fields, odd = [], []
    for c in cipher:
        path = c.get('fieldPath')
        segments = json_path_segments(path) if isinstance(path, str) and path.startswith('$') else None
        if segments is not None and all(isinstance(s, int) or s.isascii() for s in segments):
            value = segments
        elif isinstance(path, str) and path and ' > ' not in path and not path.startswith('$') and path.isascii():
            value = path
        else:
            odd.append(c)
            continue
        if value not in fields:
            fields.append(value)
    roles_lines = [f'# {TODO_MARKER}: map each field to the value it carries ("number", "cvc", "expiryMonth" or '
                   '"expiryYear") and delete fields that carry none. Suggested from the field names; confirm '
                   'against the SDK.']
    entries = []
    for f in fields:
        key = _field_key(f) if isinstance(f, list) else f
        role = _suggest_role(key)
        entries.append(f'    {json.dumps(_safe(key, 300))}: {json.dumps(role) if role else "None"},')
    roles_lines.append('ROLES = {' + ('\n' + '\n'.join(entries) + '\n' if entries else '') + '}')
    for c in odd:
        roles_lines.append(f'# {TODO_MARKER}: ciphertext at {_safe(c.get("fieldPath") or "the whole body")} '
                           f'(entry {_safe(c.get("entry"))}) is nested or not a simple field; handle it by hand.')
    if not cipher:
        roles_lines.append(f'# {TODO_MARKER}: no ciphertext field was recognised; find the request that carries '
                           'the encrypted card and add its fields and a binding.')
    cipher_lines = [f"#   entry {_safe(c.get('entry'))}  {_safe(c.get('host'))}  {_safe(c.get('path'))}  "
                    f"{_safe(c.get('fieldPath'))}  {_safe(c.get('shape'))}" for c in cipher] or ['#   none observed']
    example = provider.get('example')
    example_line = ''
    if isinstance(example, str) and example:
        example_line = f'\n# Worked example for this provider: examples/adapters/{_slug(example.rsplit("/", 1)[-1])}.'
    shapes = ', '.join(sorted({_safe(c.get('shape'), 20) for c in cipher if c.get('shape')})) or 'unknown'
    encrypt = (TEMPLATES / 'encrypt.star').read_text(encoding='utf-8')
    encrypt = (encrypt.replace('@@EXAMPLE@@', example_line).replace('@@CIPHER_EVIDENCE@@', '\n'.join(cipher_lines))
               .replace('@@CIPHER_FIELDS@@', json.dumps([_safe(f, 300) if isinstance(f, str) else
                                                         [s if isinstance(s, int) else _safe(s, 300) for s in f]
                                                         for f in fields]))
               .replace('@@ROLES@@', '\n'.join(roles_lines)).replace('@@KEY_KIND@@', _safe(kind, 20))
               .replace('@@SHAPES@@', shapes))
    sources = {'capture.star': capture, 'encrypt.star': encrypt}
    for text in sources.values():
        if '${' in text or '@@' in text or len(text.encode('utf-8')) > MAX_SOURCE_BYTES:
            raise ValueError('A scaffold breaks a function rule.')

    bindings, seen = [], set()
    for k in keys:
        when = {'host': str(k['host']).lower(), 'method': 'GET', 'path': _dotless(_path_pattern(k.get('path')))}
        if PATH_GLOB.match(when['path']) and (when['host'], when['path']) not in seen:
            seen.add((when['host'], when['path']))
            bindings.append({'key': f'capture-{len([b for b in bindings if b["function"] == "capture"]) + 1}-'
                                    f'{_slug(when["host"])[:24]}', 'function': 'capture', 'enabled': False,
                             'when': when, 'inputs': {}})
    for c in cipher:
        method = methods.get(c.get('entry')) or 'POST'
        when = {'host': str(c['host']).lower(), 'method': method if METHOD.match(method) else 'POST',
                'path': _dotless(_path_pattern(c.get('path')))}
        if PATH_GLOB.match(when['path']) and (when['host'], when['method'], when['path']) not in seen:
            seen.add((when['host'], when['method'], when['path']))
            bindings.append({'key': f'encrypt-{len([b for b in bindings if b["function"] == "encrypt"]) + 1}-'
                                    f'{_slug(when["host"])[:24]}', 'function': 'encrypt', 'enabled': False,
                             'when': when, 'inputs': {}})
    if any('.' in str(item.get('path') or '') for item in [*keys, *cipher]):
        notes.append(DOT_NOTE)
    hosts = _hosts([*card_hosts, *(b['when']['host'] for b in bindings)])
    bundle['spec'] = {'name': name, 'hosts': hosts,
                      'functions': {'capture': {'file': 'capture.star', 'extension_point': 'route.response',
                                                'inputs': []},
                                    'encrypt': {'file': 'encrypt.star', 'extension_point': 'route.request',
                                                'inputs': [{'name': 'card_label', 'required': False}]}},
                      'bindings': bindings}
    bundle['sources'] = sources
    bundle['unresolved'] += unresolved_sources(sources)
    bundle['fixtures'] = _scaffold_fixtures(bindings, hosts)
    frames = sorted({_safe(f.get('origin')) for f in profile.get('frames') or [] if isinstance(f, dict)
                     and f.get('cardFields') and f.get('origin')})
    notes.append('The card is encrypted in the browser. capture.star and encrypt.star are scaffolds: complete every '
                 f'{TODO_MARKER} line from the evidence in their comments and the provider\'s public SDK, then test '
                 'locally as in skills/vgs-checkout-adapter/references/local-larky.md with independent decryption '
                 'under a test key you own. Deployment refuses a source that still carries the marker.')
    if frames:
        notes.append('The card fields are in these frame origins; their SDK holds the encryption code: '
                     + ', '.join(frames) + '.')
    notes.append('Templates: tools/sitecheck/adapters/_template-cse' + (example_line and ' and ' + example_line.split(': ', 1)[1].rstrip('.')) + '.')
    notes.append('Capture bindings assume GET responses; encrypt bindings use the card request method or POST. '
                 'A dry run reveals no card, and the operations\' sha256 values describe the scaffold, not the '
                 'completed files.')
    return hosts


def _binding_key(index, b):
    return f"reveal-{index + 1}-{_slug(b['host'])[:24]}".strip('-')


def draft(profile, name=None):
    if not isinstance(profile, dict) or profile.get('version') != 1:
        raise ValueError('Expected a version 1 checkout frame profile.')
    style = profile.get('style')
    if style not in STYLES:
        raise ValueError(f'Unknown profile style {style!r}.')
    if name is not None and (not isinstance(name, str) or not NAME.match(name)):
        raise ValueError('Adapter name: 1-63 letters, digits, spaces, dots, dashes or underscores.')
    name = name or _default_name(profile, style)
    card_hosts = _hosts(str(r.get('host') or '').lower() for r in _card_requests(profile))
    bundle = {'version': BUNDLE_VERSION, 'style': style, 'name': name, 'spec': None, 'sources': {},
              'session': {'allowed_hosts': []}, 'operations': [], 'fixtures': [], 'unresolved': [], 'notes': []}
    unresolved, notes = bundle['unresolved'], bundle['notes']
    provider = profile.get('provider') or {}

    if style == 'no-card-traffic':
        unresolved.append({'what': 'No card-carrying request was observed. Capture the checkout again with the '
                                   "session's stand-ins typed into the card form and submitted, then profile it."})
        return bundle

    if style == 'default-swap':
        hosts = card_hosts
        notes.append('Default replacement is expected to swap the intact stand-ins in these requests; no function '
                     'is needed. This is unverified until a run through the gateway shows reveal_count rising.')
        notes.append('Create a new session with these allowed_hosts; a session cannot gain hosts after creation.')
        for req in _card_requests(profile):
            if req.get('refusal'):
                notes.append(f"Entry {req.get('entry')} on {req.get('host')} was refused by VGS "
                             f"({req['refusal']}); adding the host may not be enough.")

    elif style == 'encrypt-capture':
        hosts = _scaffold_encrypt(profile, name, provider, card_hosts, bundle)

    else:  # reveal
        hosts = []
        planned = _plan_reveal(profile, unresolved, notes)
        if planned:
            source = TEMPLATE.read_text(encoding='utf-8')
            if '${' in source or len(source.encode('utf-8')) > MAX_SOURCE_BYTES or len(REVEAL_INPUTS) > MAX_INPUTS:
                raise ValueError('The reveal template breaks a function rule.')
            sha = _sha256(source)
            spec_bindings = []
            for i, b in enumerate(planned):
                key = _binding_key(i, b)
                spec_bindings.append({'key': key, 'function': 'reveal', 'enabled': False,
                                      'when': {'host': b['host'], 'method': b['method'], 'path': b['glob']},
                                      'inputs': b['inputs']})
                bundle['fixtures'] += _fixtures({**spec_bindings[-1], '_mode': b['mode']}, b['fields'])
            hosts = sorted({b['host'] for b in planned})
            bundle['spec'] = {'name': name, 'hosts': hosts,
                              'functions': {'reveal': {'file': 'reveal.star', 'extension_point': 'route.request',
                                                       'inputs': [dict(i) for i in REVEAL_INPUTS]}},
                              'bindings': spec_bindings}
            bundle['sources'] = {'reveal.star': source}
            if len(spec_bindings) > MAX_BINDINGS:
                notes.append(f'{len(spec_bindings)} bindings exceed the tenant limit of {MAX_BINDINGS}.')
            routes = {}
            for b in spec_bindings:
                routes.setdefault((b['when']['host'], b['when']['method']), []).append(b['key'])
            for (host, method), keys in sorted(routes.items()):
                if len(keys) > 1:
                    notes.append(f'{method} {host} has {len(keys)} bindings ({", ".join(keys)}). The gateway path '
                                 'glob can match across "/", so enabling them may return 409 destination_overlap; '
                                 'merge them or narrow the paths.')
            notes.append('The generic reveal function writes a PAN typed with spaces or dashes back without them, and '
                         'serializes JSON bodies again (values kept; whitespace and escaping may change).')
            notes.append('Bindings are disabled. After enabling, allow up to about 120 seconds for them to reach the '
                         'proxy, and create a new session naming this adapter: a session cannot change adapter.')
            notes.append('A dry run has no card: the reveal fixtures fail there by design. Dry-run only the '
                         'passthrough fixtures; test reveals locally or through a session.')
            notes.append('The field lists are sent as JSON text in constant inputs. The function also accepts an '
                         'already-parsed list; which form the gateway delivers is unverified until a gateway run.')
        else:
            notes.append('No request could be mapped to the generic reveal function.')

    bundle['session']['allowed_hosts'] = hosts[:MAX_SESSION_HOSTS]
    if len(hosts) > MAX_SESSION_HOSTS:
        notes.append(f'{len(hosts)} hosts exceed the session limit of {MAX_SESSION_HOSTS}; only the first '
                     f'{MAX_SESSION_HOSTS} are listed.')
    ops = [{'step': 'destination', 'host': h, 'action': 'guarded'} for h in hosts]
    if bundle['spec']:
        for key, f in bundle['spec']['functions'].items():
            ops.append({'step': 'function', 'key': key, 'file': f['file'], 'extension_point': f['extension_point'],
                        'inputs': [dict(i) for i in f['inputs']], 'sha256': _sha256(bundle['sources'][f['file']])})
        ops.append({'step': 'adapter', 'name': name})
        ops += [{'step': 'binding', 'key': b['key'], 'function': b['function'], 'when': b['when'],
                 'inputs': b['inputs'], 'enabled': False} for b in bundle['spec']['bindings']]
    bundle['operations'] = ops
    if hosts:
        notes.append('An existing destination with action block must not be overridden; a guarded destination '
                     'that already exists is reused.')
    return bundle


if __name__ == '__main__':
    import sys
    print(json.dumps(draft(json.load(sys.stdin)), indent=1, sort_keys=True))
