"""Checkout frame profile: what a finalized capture shows about where and how a checkout sends the card.

`build_profile(har['log'], standins)` is pure: no I/O, no network, no Playwright. It searches the requests the browser
sent for the session's stand-in values and, when none appear, for encrypted card fields and the key they need. The
result is redacted by construction: hosts, paths, field paths, shapes, counts and entry indexes only. It never holds a
stand-in, a body, a header value, a cookie or a query value.

Field paths: form, query and header fields are named as sent (`cardNumber`); JSON paths start at `$`
(`$.card.number`, `$.items[0].pan`); a value nested in a string field joins both with ` > ` (`payload > $.card.number`).

Read skills/vgs-checkout-adapter/references/har-review.md before acting on a profile: the style is a starting
hypothesis for an adapter, not proof that one works.
"""
import base64
import binascii
import json
import math
import re
from urllib.parse import parse_qsl, unquote, urlsplit

VERSION = 1
MAX_BODY_CHARS = 2000000
MAX_DEPTH = 12
MAX_NODES = 20000
MAX_ITEMS = 50

# Providers with a worked example under examples/adapters, matched on host suffix.
PROVIDERS = (
    ('adyen', ('adyen.com', 'adyenpayments.com')),
    ('cybersource', ('cybersource.com',)),
    ('stripe', ('stripe.com', 'stripe.network')),
    ('oppwa', ('oppwa.com',)),
)

MAX_FRAME_DEPTH = 20

# Session-replay, analytics, tag-manager, error-tracking and advertising hosts (suffix match). Defence in depth
# only: a request to one of these that carries a stand-in is flagged for review. This list is not complete.
KNOWN_TRACKERS = (
    'google-analytics.com', 'googletagmanager.com', 'doubleclick.net', 'googlesyndication.com', 'googleadservices.com',
    'facebook.com', 'facebook.net', 'tiktok.com', 'snapchat.com', 'pinterest.com', 'bing.com', 'linkedin.com',
    'hotjar.com', 'hotjar.io', 'fullstory.com', 'logrocket.com', 'logrocket.io', 'lr-ingest.io', 'lr-in.com',
    'clarity.ms', 'mouseflow.com', 'smartlook.com', 'quantummetric.com', 'contentsquare.net', 'glassboxdigital.io',
    'sentry.io', 'bugsnag.com', 'datadoghq.com', 'datadoghq.eu', 'nr-data.net', 'newrelic.com',
    'segment.com', 'segment.io', 'mixpanel.com', 'amplitude.com', 'heap.io', 'heapanalytics.com',
)


def known_tracker(host):
    host = str(host or '').lower().rstrip('.')
    return any(host == suffix or host.endswith('.' + suffix) for suffix in KNOWN_TRACKERS)


SKIP_TYPES = {'hidden', 'submit', 'button', 'checkbox', 'radio', 'image', 'reset', 'file', 'email', 'search', 'url',
              'password', 'color', 'range', 'date'}
AUTOCOMPLETE = {'cc-number': 'card_number', 'cc-csc': 'card_cvc', 'cc-exp': 'card_expiry',
                'cc-exp-month': 'card_expiry', 'cc-exp-year': 'card_expiry', 'cc-name': 'card_holder',
                'cc-given-name': 'card_holder', 'cc-family-name': 'card_holder'}
# Compact (lowercase, letters and digits only) markers; checked in this order.
ROLE_MARKERS = (
    ('card_holder', ('cardholder', 'nameoncard', 'holdername', 'ccname', 'cardname', 'holdersname')),
    ('card_cvc', ('cvc', 'cvv', 'csc', 'cvn', 'securitycode', 'cardcode', 'verificationcode', 'cardverification')),
    ('card_expiry', ('expiry', 'expiration', 'expdate', 'expirydate', 'ccexp', 'cardexp', 'mmyy', 'mmyyyy',
                     'validthru', 'expmonth', 'expyear', 'expirationmonth', 'expirationyear')),
    ('card_number', ('cardnumber', 'ccnumber', 'ccnum', 'cardnum', 'creditcard', 'cardno', 'numberoncard',
                     'primaryaccountnumber')),
)
HINT_ATTRS = ('autocomplete', 'name', 'id', 'placeholder', 'aria-label', 'inputmode')


def _compact(text):
    return re.sub(r'[^a-z0-9]', '', str(text or '').lower())


def _safe_text(text, limit=80):
    """Attribute text for output: long digit runs (placeholders like 4111 1111 …) are masked."""
    return re.sub(r'\d(?:[\d \-]{4,}\d)', '#', str(text))[:limit]


def classify_field(attrs):
    """Role of one input from its attributes (`tag`, `type`, `name`, `id`, `autocomplete`, `placeholder`,
    `aria-label`, `inputmode`, `maxlength`, `data`): card_number, card_cvc, card_expiry, card_holder, or None."""
    if not isinstance(attrs, dict): return None
    if str(attrs.get('type') or '').lower() in SKIP_TYPES: return None
    for token in str(attrs.get('autocomplete') or '').lower().split():
        if token in AUTOCOMPLETE: return AUTOCOMPLETE[token]
    data = attrs.get('data') if isinstance(attrs.get('data'), dict) else {}
    texts = [attrs.get(k) for k in ('name', 'id', 'placeholder', 'aria-label')]
    texts += [str(k)[5:] if str(k).startswith('data-') else k for k in data] + list(data.values())
    compact = [_compact(t) for t in texts if t]
    for role, markers in ROLE_MARKERS:
        if any(m in c for c in compact for m in markers): return role
    # A bare token `pan`, or a placeholder of grouped digits, also marks a card number.
    if any(re.fullmatch(r'(?:card)?pan', c) for c in compact): return 'card_number'
    if re.fullmatch(r'\s*\d{4}([ \-]?)\d{4}\1\d{4}\1\d{1,7}\s*', str(attrs.get('placeholder') or '')): return 'card_number'
    if re.fullmatch(r'\s*mm\s*/\s*yy(yy)?\s*', str(attrs.get('placeholder') or '').lower()): return 'card_expiry'
    return None


def _css_value(value):
    return str(value).replace('\\', '\\\\').replace('"', '\\"')


def _selector(attrs):
    tag = str(attrs.get('tag') or 'input').lower()
    if tag not in ('input', 'select', 'textarea'): tag = 'input'
    for key in ('name', 'id', 'autocomplete'):
        if attrs.get(key): return f'{tag}[{key}="{_css_value(_safe_text(attrs[key], 120))}"]'
    data = attrs.get('data') if isinstance(attrs.get('data'), dict) else {}
    for key, value in data.items():
        if classify_field({'data': {key: value}}):
            return f'{tag}[{_css_value(key)}="{_css_value(_safe_text(value, 60))}"]'
    if attrs.get('placeholder'): return f'{tag}[placeholder="{_css_value(_safe_text(attrs["placeholder"]))}"]'
    if attrs.get('aria-label'): return f'{tag}[aria-label="{_css_value(_safe_text(attrs["aria-label"]))}"]'
    return tag


def _hints(attrs, role):
    hints = []
    for key in HINT_ATTRS:
        value = attrs.get(key)
        if value and classify_field({'tag': attrs.get('tag'), key: value}) == role:
            hints.append(f'{key}={_safe_text(value, 60)}')
    data = attrs.get('data') if isinstance(attrs.get('data'), dict) else {}
    for key, value in data.items():
        if classify_field({'data': {key: value}}) == role: hints.append(f'{_safe_text(key, 60)}={_safe_text(value, 60)}')
    if attrs.get('maxlength'): hints.append(f'maxlength={_safe_text(attrs["maxlength"], 8)}')
    return hints[:6]


def _origin(url):
    parts = urlsplit(url or '')
    if parts.scheme not in ('http', 'https') or not parts.hostname: return None
    return f'{parts.scheme}://{parts.hostname}{":" + str(parts.port) if parts.port else ""}'


def _bare(url):
    parts = urlsplit(url or '')
    if parts.scheme not in ('http', 'https'): return None
    return f'{_origin(url)}{parts.path}'


def _path_pattern(path):
    def idlike(segment):
        return bool(re.fullmatch(r'\d{3,}', segment) or re.fullmatch(r'[0-9a-fA-F-]{16,}', segment)
                    or (len(segment) >= 16 and re.search(r'\d', segment) and re.fullmatch(r'[A-Za-z0-9_.~=-]+', segment)))
    return '/'.join('*' if idlike(s) else s for s in (path or '/').split('/')) or '/'


def _entropy(text):
    if not text: return 0.0
    counts = {}
    for c in text: counts[c] = counts.get(c, 0) + 1
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _b64decode(text):
    padded = text + '=' * (-len(text) % 4)
    try:
        if re.search(r'[-_]', text): return base64.urlsafe_b64decode(padded)
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return None


def _decoded(content):
    """Text of a HAR postData or response content, decoding base64 as mcp_capture writes it. None if absent."""
    if not isinstance(content, dict) or not isinstance(content.get('text'), str): return None
    text = content['text']
    if (content.get('_encoding') or content.get('encoding')) == 'base64':
        data = _b64decode(text)
        if data is None: return None
        text = data.decode('utf-8', errors='replace')
    return text[:MAX_BODY_CHARS]


def _header(headers, name):
    for h in headers or []:
        if isinstance(h, dict) and str(h.get('name', '')).lower() == name: return str(h.get('value', ''))
    return ''


def _needles(standins):
    out = []
    for role in ('card_number', 'card_cvc'):
        for value in (standins or {}).get(role) or []:
            value = str(value or '').strip()
            if len(value) < 3: continue
            out.append((role, value))
            digits = re.sub(r'\D', '', value)
            if role == 'card_number' and digits != value and len(digits) >= 12: out.append((role, digits))
    return out


def _json_key(path, key):
    key = str(key)
    return f'{path}.{key}' if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', key) else f'{path}[{json.dumps(key)}]'


class _Search:
    """Bounded search of one request for stand-in values."""

    def __init__(self, needles):
        self.needles, self.nodes = needles, 0

    def string(self, value, path, depth=0):
        """[(role, path, form)] for one string value."""
        self.nodes += 1
        if self.nodes > MAX_NODES or depth > MAX_DEPTH or not value: return []
        stripped = value.strip()
        if stripped[:1] in '{[' and len(stripped) > 1:
            try:
                inner = self.json(json.loads(stripped), f'{path} > $' if path else '$', depth + 1)
            except (ValueError, RecursionError):
                inner = []
            if inner: return [(role, p, 'json-in-string') for role, p, _ in inner]
        hits = []
        for role, needle in self.needles:
            if value == needle:
                hits.append((role, path, 'exact'))
            elif role == 'card_number' and len(value) <= 40 and re.fullmatch(r'[\d \-]+', value) \
                    and re.sub(r'\D', '', value) == needle:
                hits.append((role, path, 'spaced'))
            elif role == 'card_number' and (needle in value or any(
                    re.sub(r'\D', '', m) == needle for m in re.findall(r'\d{4}(?:[ \-]\d{2,7}){2,4}', value))):
                hits.append((role, path, 'embedded'))
        if hits: return hits
        if len(stripped) >= 12 and re.fullmatch(r'[A-Za-z0-9+/_-]+={0,2}', stripped):
            data = _b64decode(stripped.rstrip('='))
            if data:
                try:
                    inner = self.string(data.decode('utf-8'), path, depth + 1)
                except UnicodeDecodeError:
                    inner = []
                return [(role, p, 'base64') for role, p, _ in inner]
        return []

    def json(self, value, path, depth=0):
        self.nodes += 1
        if self.nodes > MAX_NODES or depth > MAX_DEPTH: return []
        if isinstance(value, dict):
            return [hit for k, v in value.items() for hit in self.json(v, _json_key(path, k), depth + 1)]
        if isinstance(value, list):
            return [hit for i, v in enumerate(value) for hit in self.json(v, f'{path}[{i}]', depth + 1)]
        if isinstance(value, bool) or value is None: return []
        if isinstance(value, (int, float)):
            text = str(value)
            return [(role, path, 'exact') for role, needle in self.needles if text == needle]
        return self.string(str(value), path, depth)


def _body_fields(text, mime):
    """('json', parsed) | ('form', pairs) | ('text', text) for a request body."""
    stripped = text.strip()
    if 'json' in mime or stripped[:1] in '{[':
        try:
            return 'json', json.loads(stripped)
        except (ValueError, RecursionError):
            pass
    if 'x-www-form-urlencoded' in mime or re.fullmatch(r'[^\s=&]+=[^\s&]*(?:&[^\s=&]+=[^\s&]*)*', stripped):
        try:
            return 'form', parse_qsl(stripped, keep_blank_values=True, max_num_fields=5000)
        except ValueError:
            pass
    return 'text', text


def _card_fields(request, needles):
    search, fields = _Search(needles), []

    def add(hits, location):
        for role, path, form in hits:
            row = {'role': role, 'location': location, 'path': path, 'form': form}
            if row not in fields: fields.append(row)

    query = request.get('queryString')
    if not isinstance(query, list):
        query = [{'name': k, 'value': v} for k, v in parse_qsl(urlsplit(request.get('url', '')).query, keep_blank_values=True)]
    for q in query:
        if isinstance(q, dict): add(search.string(str(q.get('value', '')), str(q.get('name', ''))), 'query')
    for h in request.get('headers') or []:
        if isinstance(h, dict): add(search.string(str(h.get('value', '')), str(h.get('name', '')).lower()), 'header')
    post = request.get('postData') or {}
    text = _decoded(post)
    mime = str(post.get('mimeType') or _header(request.get('headers'), 'content-type')).lower()
    if text is None and isinstance(post.get('params'), list):
        for p in post['params']:
            if isinstance(p, dict): add(search.string(str(p.get('value', '')), str(p.get('name', ''))), 'form')
    elif text:
        kind, parsed = _body_fields(text, mime)
        if kind == 'json': add(search.json(parsed, '$'), 'json')
        elif kind == 'form':
            for name, value in parsed: add(search.string(value, name), 'form')
        else:
            for role, needle in search.needles:
                if text.strip() == needle: add([(role, None, 'exact')], 'text')
                elif role == 'card_number' and needle in text: add([(role, None, 'embedded')], 'text')
    return fields


CARD_LIKE = re.compile(r'(?<![A-Za-z0-9_.])(?:\d[ -]?){12,18}\d(?![A-Za-z0-9_.])')
CARD_FIELD = re.compile(r'card|cc|pan|acct|account|number', re.I)
MAX_CARD_LIKE = 5


def _luhn(digits):
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9: n -= 9
        total += n
    return total % 10 == 0


def _card_like(value, standin_digits):
    """True when the string holds a card-shaped number that is not a stand-in: 13-19 digits, optionally grouped by
    spaces or hyphens, Luhn-valid, starting like a card network (2-6). Timestamps (start 1), order numbers and
    phone numbers mostly fail these. The number itself is never returned."""
    if not isinstance(value, str) or _token_shaped(value.strip()):
        return False
    for match in CARD_LIKE.finditer(value[:MAX_BODY_CHARS]):
        digits = re.sub(r'\D', '', match.group())
        if 13 <= len(digits) <= 19 and digits[0] in '23456' and digits not in standin_digits and _luhn(digits):
            return True
    return False


def _card_like_fields(request, standin_digits):
    """(found, a field name looks card-related) for a request's query, path segments, form or JSON values, or text body."""
    found, named = False, False

    def visit(name, value, depth=0):
        nonlocal found, named
        if depth > MAX_DEPTH: return
        if isinstance(value, dict):
            for k, v in value.items(): visit(str(k), v, depth + 1)
        elif isinstance(value, list):
            for v in value: visit(name, v, depth + 1)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            visit(name, str(value), depth + 1)
        elif isinstance(value, str) and _card_like(value, standin_digits):
            found = True
            named = named or bool(CARD_FIELD.search(name or ''))

    query = request.get('queryString')
    if not isinstance(query, list):
        query = [{'name': k, 'value': v} for k, v in parse_qsl(urlsplit(request.get('url', '')).query, keep_blank_values=True)]
    for q in query:
        if isinstance(q, dict): visit(str(q.get('name', '')), str(q.get('value', '')))
    # Decoded URL path segments too: a card number in a path is still a card that is not the stand-in.
    for segment in urlsplit(request.get('url', '')).path.split('/'):
        if segment: visit('', unquote(segment))
    post = request.get('postData') or {}
    text = _decoded(post)
    if text:
        kind, parsed = _body_fields(text, str(post.get('mimeType') or _header(request.get('headers'), 'content-type')).lower())
        if kind == 'json': visit('', parsed)
        elif kind == 'form':
            for name, value in parsed: visit(name, value)
        else: visit('', text)
    return found, named


def _token_shaped(s):
    """API keys, client tokens, JWT/JWS and captcha responses: long and random, but not an encrypted card."""
    if re.match(r'(?:pk|sk|rk)_(?:test|live)_', s) or re.match(r'(?:tok|pm|src|seti|pi|card|cus|sess|cs)_[A-Za-z0-9]', s):
        return True
    parts = s.split('.')
    if len(parts) == 3 and all(re.fullmatch(r'[A-Za-z0-9_-]+', p) for p in parts[:2]) and s.startswith('eyJ'):
        return True  # A signed token (header.payload.signature), not a JWE (five parts).
    if s.startswith(('P0_eyJ', 'P1_eyJ', 'E0_eyJ')) or (s.startswith('03A') and len(s) > 200
                                                       and not re.fullmatch(r'[0-9a-fA-F]+', s)):
        return True  # hCaptcha and reCAPTCHA response tokens.
    return False


def _cipher_shape(value):
    s = value.strip()
    if s.startswith('adyenjs_'): return 'adyenjs'
    if _token_shaped(s): return None
    parts = s.split('.')
    if len(parts) == 5 and len(s) >= 80 and all(re.fullmatch(r'[A-Za-z0-9_-]*', p) for p in parts) and parts[0]:
        header = _b64decode(parts[0])
        try:
            parsed = json.loads(header.decode('utf-8')) if header else None
            if isinstance(parsed, dict) and 'enc' in parsed: return 'jwe'
        except (ValueError, UnicodeDecodeError):
            pass
    if len(s) >= 64 and len(s) % 2 == 0 and re.fullmatch(r'[0-9a-fA-F]+', s): return 'hex'
    if len(s) >= 64 and re.fullmatch(r'[A-Za-z0-9+/_-]+={0,2}', s) and _entropy(s) >= 4.5: return 'base64'
    if len(s) >= 96 and not re.search(r'\s|://', s) and _entropy(s) >= 4.8: return 'unknown'
    return None


def _cipher_fields(request):
    post = request.get('postData') or {}
    text = _decoded(post)
    if not text: return []
    out, nodes = [], [0]

    def walk(value, path, depth):
        nodes[0] += 1
        if nodes[0] > MAX_NODES or depth > MAX_DEPTH: return
        if isinstance(value, dict):
            for k, v in value.items(): walk(v, _json_key(path, k), depth + 1)
        elif isinstance(value, list):
            for i, v in enumerate(value): walk(v, f'{path}[{i}]', depth + 1)
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped[:1] in '{[':
                try:
                    return walk(json.loads(stripped), f'{path} > $', depth + 1)
                except (ValueError, RecursionError):
                    pass
            shape = _cipher_shape(value)
            if shape: out.append((path, shape))

    kind, parsed = _body_fields(text, str(post.get('mimeType') or _header(request.get('headers'), 'content-type')).lower())
    if kind == 'json': walk(parsed, '$', 0)
    elif kind == 'form':
        for name, value in parsed: walk(value, name, 0)
    else:
        shape = _cipher_shape(text)
        if shape: out.append((None, shape))
    return out


def _key_kind(text):
    if re.search(r'-----BEGIN (?:RSA )?PUBLIC KEY-----', text): return 'pem'
    if re.search(r'"kty"\s*:', text) and re.search(r'"(?:n|x)"\s*:', text): return 'jwk'
    for payload in re.findall(r'\beyJ[A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.', text)[:20]:
        data = _b64decode(payload)
        if data and b'"kty"' in data: return 'jwk'
    if re.search(r'\b10001\|[0-9A-Fa-f]{128,}', text) or \
            re.search(r'(?i)modulus"?\s*[:=]\s*"?[0-9a-f]{128,}', text): return 'rsa-modulus'
    return None


def _refusal(response):
    if not isinstance(response, dict) or not isinstance(response.get('status'), int) \
            or not 400 <= response['status'] < 500: return None
    text = _decoded(response.get('content') or {})
    try:
        body = json.loads(text or '')
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or body.get('error') != 'reveal_refused': return None
    reason = body.get('reason')
    return reason if isinstance(reason, str) and re.fullmatch(r'[a-z_]{1,40}', reason) else 'other'


def _provider(hosts):
    for host in hosts:
        for name, suffixes in PROVIDERS:
            if host and any(host == s or host.endswith('.' + s) for s in suffixes):
                return {'name': name, 'example': f'examples/adapters/{name}'}
    return {'name': None, 'example': None}


def _scrub(value, needles):
    """Last line of defence: no stand-in survives in any output string."""
    if isinstance(value, dict): return {k: _scrub(v, needles) for k, v in value.items()}
    if isinstance(value, list): return [_scrub(v, needles) for v in value]
    if isinstance(value, str):
        for _, needle in needles:
            # Short values (a CVC) only as a whole token, so request IDs and hex stay intact.
            bound = r'[A-Za-z0-9]' if len(needle) < 6 else r'\d'
            value = re.sub(f'(?<!{bound}){re.escape(needle)}(?!{bound})', '[redacted]', value)
    return value


def build_profile(log, standins):
    """Profile one finalized capture (`har['log']`) against the session's stand-ins
    (`{'card_number': [...], 'card_cvc': [...]}`). See the module docstring for what the output may contain."""
    log = log if isinstance(log, dict) else {}
    meta = log.get('_capture') if isinstance(log.get('_capture'), dict) else {}
    # Keep HAR positions: profile entry indexes are zero-based indexes into log['entries'].
    entries = [e if isinstance(e, dict) else {} for e in log.get('entries') or []]
    needles = _needles(standins)
    evidence, limits = [], []

    page_url = meta.get('testUrl') or meta.get('url') or ''
    page_host = urlsplit(page_url).hostname
    if not page_host:
        page_host = next((urlsplit((e.get('request') or {}).get('url', '')).hostname for e in entries
                          if e.get('_resourceType') == 'document' and e.get('_frameIsMain') is not False), None)

    # Frames with card-like fields.
    frames, card_origins = [], set()
    inventory = meta.get('frames')
    if not isinstance(inventory, list):
        limits.append('The capture has no frame inventory (recorded before frame attribution, or the tab closed '
                      'first), so card fields inside frames are unknown.')
        inventory = []
    unreadable = sum(1 for f in inventory if isinstance(f, dict) and f.get('error'))
    if unreadable: limits.append(f'{unreadable} frame(s) could not be read; their fields are unknown.')
    for frame in inventory:
        if not isinstance(frame, dict): continue
        fields = []
        for attrs in frame.get('inputs') or []:
            role = classify_field(attrs)
            if role:
                row = {'role': role, 'selector': _selector(attrs), 'hints': _hints(attrs, role)}
                if row not in fields: fields.append(row)
        if fields:
            origin = frame.get('origin') or _origin(frame.get('url'))
            frames.append({'url': _bare(frame.get('url')), 'origin': origin, 'parentOrigin': frame.get('parentOrigin'),
                           'crossOrigin': bool(frame.get('crossOrigin')), 'cardFields': fields[:20]})
            if origin: card_origins.add(origin)
    # Frame URL -> whether any frame at that URL has card fields, and whether it is the main frame.
    frame_index = {}
    for frame in inventory:
        if not isinstance(frame, dict) or not _bare(frame.get('url')): continue
        has = any(classify_field(attrs) for attrs in frame.get('inputs') or [])
        known = frame_index.get(_bare(frame['url']), (False, None))
        main = frame.get('parentOrigin') is None and not frame.get('crossOrigin')
        frame_index[_bare(frame['url'])] = (known[0] or has, main if known[1] is None else known[1] and main)
    have_inventory = isinstance(meta.get('frames'), list)
    # Frame URL -> (origin, parent frame URL), for ancestry.
    frame_tree = {}
    for frame in inventory:
        if isinstance(frame, dict) and _bare(frame.get('url')):
            url = _bare(frame['url'])
            frame_tree.setdefault(url, (frame.get('origin') or _origin(frame['url']), _bare(frame.get('parentUrl'))))

    def frame_facts(entry):
        url = _bare(entry.get('_frameUrl'))
        is_main = entry.get('_frameIsMain') if isinstance(entry.get('_frameIsMain'), bool) else None
        if not have_inventory or not url or url not in frame_index:
            return None, is_main
        has, main = frame_index[url]
        return has, is_main if is_main is not None else main

    def is_ancestor(sender, url):
        """True when `sender` is a parent, grandparent, … of the frame at `url` (bounded walk, cycle-safe)."""
        seen = set()
        parent = frame_tree.get(url, (None, None))[1]
        while parent and parent not in seen and len(seen) < MAX_FRAME_DEPTH:
            if parent == sender: return True
            seen.add(parent)
            parent = frame_tree.get(parent, (None, None))[1]
        return False

    def card_relation(entry):
        """'self' | 'same-origin' | 'ancestor' | 'none' | None: how the sending frame relates to the card fields."""
        sender = _bare(entry.get('_frameUrl'))
        if not have_inventory or not sender or sender not in frame_index:
            return None
        if frame_index[sender][0]:
            return 'self'
        origin = frame_tree.get(sender, (None, None))[0]
        card_urls = [url for url, (has, _) in frame_index.items() if has and url != sender]
        # The page sends what a provider's cross-origin frame handed it (a page script cannot read into that frame).
        if any(is_ancestor(sender, url) and frame_tree.get(url, (None, None))[0] != origin for url in card_urls):
            return 'ancestor'
        # A sibling controller frame of the same origin as the frame with the fields; not its own ancestor page.
        if origin and any(frame_tree.get(url, (None, None))[0] == origin and not is_ancestor(sender, url) for url in card_urls):
            return 'same-origin'
        return 'none'

    for f in frames:
        roles = sorted({c['role'] for c in f['cardFields']})
        where = 'a cross-origin frame' if f['crossOrigin'] else ('the page' if not f['parentOrigin'] else 'a same-origin frame')
        evidence.append(f'Card-like fields ({", ".join(roles)}) in {where} from {urlsplit(f["origin"] or "").hostname}.')

    # Requests carrying stand-ins, encrypted fields, and key material.
    card_requests, ciphertext, keys = [], [], []
    card_like = []  # (rank, entry index, row): card-shaped numbers that are not this session's stand-ins.
    standin_digits = {re.sub(r'\D', '', value) for role, value in needles if role == 'card_number'}
    unavailable = 0
    for index, entry in enumerate(entries):
        request = entry.get('request') if isinstance(entry.get('request'), dict) else {}
        response = entry.get('response') if isinstance(entry.get('response'), dict) else {}
        url = urlsplit(request.get('url', ''))
        host, method = url.hostname, str(request.get('method') or '').upper()
        frame_origin = _origin(entry.get('_frameUrl'))
        if method in ('POST', 'PUT', 'PATCH') and _decoded(request.get('postData') or {}) is None \
                and not (request.get('postData') or {}).get('params') and (request.get('bodySize') or 0) != 0:
            unavailable += 1
        fields = _card_fields(request, needles) if needles else []
        if not fields and not known_tracker(host):
            # A card typed that is not the session's stand-in (diagnosis only; never changes the style).
            found, named = _card_like_fields(request, standin_digits)
            if found:
                relation = card_relation(entry)
                rank = (0 if named else 1) + (0 if relation in ('self', 'same-origin', 'ancestor') else 2)
                # Id-like segments are starred; any card-shaped run left in the path (e.g. %20-grouped) is masked too.
                path = re.sub(r'(?:\d(?:%20|[ -])?){12,18}\d', '*', _path_pattern(url.path))
                card_like.append((rank, index, {'entry': index, 'host': host, 'method': method,
                                                'path': path, 'frameCardRelation': relation}))
        if fields and len(card_requests) < MAX_ITEMS:
            post = request.get('postData') or {}
            content_type = str(post.get('mimeType') or _header(request.get('headers'), 'content-type'))
            has_fields, is_main = frame_facts(entry)
            tracker = known_tracker(host)
            card_requests.append({
                'frameHasCardFields': has_fields, 'frameIsMain': is_main, 'frameCardRelation': card_relation(entry),
                'knownTracker': tracker,
                'entry': index, 'requestId': entry.get('_requestId'), 'host': host, 'method': method,
                'path': url.path or '/', 'pathPattern': _path_pattern(url.path),
                'contentType': content_type.split(';')[0].strip().lower() or None, 'frameOrigin': frame_origin,
                'status': response.get('status'), 'fields': fields, 'refusal': _refusal(response)})
        # A request that already carries the plaintext card number is not ciphertext evidence: its other long values
        # are keys, tokens and IDs. Ciphertext in a different request still counts.
        if method in ('POST', 'PUT', 'PATCH') and not any(f['role'] == 'card_number' for f in fields):
            for path, shape in _cipher_fields(request):
                if len(ciphertext) < MAX_ITEMS:
                    ciphertext.append({'entry': index, 'host': host, 'path': url.path or '/', 'fieldPath': path,
                                       'shape': shape, '_frameOrigin': frame_origin})
        if entry.get('_resourceType') not in ('image', 'font', 'stylesheet', 'media') and len(keys) < 20:
            kind = _key_kind(_decoded(response.get('content') or {}) or '')
            if kind: keys.append({'entry': index, 'host': host, 'path': url.path or '/', 'kind': kind})

    # A short CVC stand-in coincides with quantities and IDs: a CVC match counts only on a host that also received
    # the card number. Without a card-number stand-in the matches are kept, at low confidence.
    # (Without one, no card_number field can exist, and the CVC-only branch below sets confidence 'low'.)
    if any(role == 'card_number' for role, _ in needles):
        number_hosts = {r['host'] for r in card_requests if any(f['role'] == 'card_number' for f in r['fields'])}
        dropped = 0
        for r in card_requests:
            if r['host'] not in number_hosts:
                dropped += sum(1 for f in r['fields'] if f['role'] == 'card_cvc')
                r['fields'] = [f for f in r['fields'] if f['role'] != 'card_cvc']
        card_requests = [r for r in card_requests if r['fields']]
        if dropped:
            evidence.append(f'{dropped} security-code match(es) on hosts that never received the card number were ignored.')
    for r in card_requests:
        if r['knownTracker']:
            evidence.append(f"Entry {r['entry']}: {r['host']} is a known analytics, session-replay or advertising host.")

    # Ciphertext counts only from a card-field frame, after key material, or with an explicit provider marker.
    first_key = min((k['entry'] for k in keys), default=None)
    key_hosts = {k['host'] for k in keys}
    qualified = []
    for c in ciphertext:
        from_card_frame = c['_frameOrigin'] in card_origins
        after_key = first_key is not None and (c['entry'] > first_key or c['host'] in key_hosts)
        if from_card_frame or after_key or c['shape'] in ('adyenjs', 'jwe'):
            qualified.append(dict({k: v for k, v in c.items() if k != '_frameOrigin'}, _strong=from_card_frame or after_key))
    strong = any(c['_strong'] for c in qualified)
    for c in qualified: c.pop('_strong')
    encryption = {'suspected': bool(qualified), 'ciphertextFields': qualified, 'keySources': keys}

    # Style and confidence.
    number_fields = [f for r in card_requests for f in r['fields'] if f['role'] == 'card_number']
    any_fields = [f for r in card_requests for f in r['fields']]
    refusals = [r for r in card_requests if r['refusal']]
    if not needles:
        limits.append('No stand-in values were supplied, so plaintext card fields cannot be recognized.')
    if any_fields:
        considered = number_fields or any_fields
        transformed = [f for f in considered if f['form'] != 'exact' or f['location'] not in ('form', 'json')]
        style = 'reveal' if transformed else 'default-swap'
        if not number_fields:
            confidence = 'low'
            evidence.append('Only the CVC stand-in was found; the card number may travel another way.')
        elif style == 'default-swap':
            ok = all(isinstance(r['status'], int) and 200 <= r['status'] < 400 for r in card_requests) and not refusals
            confidence = 'high' if ok else 'medium'
        else:
            confidence = 'medium' if any(f['location'] in ('form', 'json') for f in considered) else 'low'
        for r in card_requests:
            forms = ', '.join(sorted({f'{f["role"]} {f["form"]} in {f["location"]}' for f in r['fields']}))
            evidence.append(f'Entry {r["entry"]}: {r["method"]} to {r["host"]} carries {forms}.')
        if transformed:
            evidence.append('At least one stand-in is not a whole form or JSON field value, so the default replacement '
                            'alone is unlikely to cover it.')
        limits.append('Which value shapes and locations the gateway\'s default replacement handles is not established '
                      'by this capture.')
        if qualified: evidence.append('Encrypted-looking fields were also sent; check whether they carry card data.')
    elif qualified:
        style = 'encrypt-capture'
        # High needs both independent signals: key material and ciphertext from a frame with card fields.
        from_card_frame = any(e.get('_frameUrl') and _origin(e['_frameUrl']) in card_origins
                              for e in (entries[c['entry']] for c in qualified))
        confidence = 'high' if keys and from_card_frame else ('medium' if strong else 'low')
        shapes = sorted({c['shape'] for c in qualified})
        evidence.append(f'No stand-in appears in any request; {len(qualified)} field(s) look encrypted ({", ".join(shapes)}).')
        if keys: evidence.append(f'Key material ({", ".join(sorted({k["kind"] for k in keys}))}) was fetched from '
                                 f'{", ".join(sorted({k["host"] or "?" for k in keys}))}.')
        limits.append('Ciphertext is recognized by shape alone; whether it carries the card, and which key encrypted '
                      'it, needs the provider SDK or a test with owned keys.')
    else:
        style = 'no-card-traffic'
        gaps = any(meta.get(k) for k in ('omittedRequests', 'bodyErrors', 'incompleteEntries')) or unavailable
        confidence = 'low' if gaps or not needles or frames else 'medium'
        evidence.append('No request carries a stand-in or an encrypted-looking card field.')
        if frames: evidence.append('Card fields were present: the card may not have been typed or submitted.')
    for r in refusals:
        evidence.append(f'Entry {r["entry"]}: VGS refused the reveal ({r["refusal"]}).')

    limits.append('The browser capture precedes VGS transformation: it shows what the page sent, not what the gateway '
                  'forwarded or what the provider accepted. A 2xx status does not prove a payment succeeded.')
    if meta.get('excludedRequests'):
        limits.append(f'{meta["excludedRequests"]} request(s) were excluded by the recording filter and were not examined.')
    if meta.get('omittedRequests'):
        limits.append(f'{meta["omittedRequests"]} request(s) were omitted at the capture limit.')
    if meta.get('bodyErrors') or unavailable:
        limits.append(f'{max(int(meta.get("bodyErrors") or 0), unavailable)} body(ies) were unavailable or over the size limit.')
    if meta.get('incompleteEntries'):
        limits.append(f'{meta["incompleteEntries"]} request(s) did not complete during the capture.')

    hosts = [r['host'] for r in card_requests] + [c['host'] for c in qualified] + [k['host'] for k in keys] \
        + [urlsplit(f['origin'] or '').hostname for f in frames]
    profile = {'version': VERSION, 'page': {'host': page_host}, 'frames': frames, 'cardRequests': card_requests,
               'encryption': encryption, 'style': style, 'confidence': confidence, 'evidence': evidence,
               'provider': _provider(hosts), 'limits': limits,
               # Requests carrying a card-shaped number that is not a stand-in: card-named fields and card frames
               # first, then capture order. No value and no surrounding text.
               'cardLikeWithoutStandin': [row for _, _, row in sorted(card_like, key=lambda item: item[:2])][:MAX_CARD_LIKE]}
    return _scrub(profile, needles)
