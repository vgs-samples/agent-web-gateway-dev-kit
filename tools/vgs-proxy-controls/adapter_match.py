"""Recognize an adapter the tenant already has for a checkout. Pure functions: no I/O, no helper imports.

`existing_adapter(card_requests, bindings, adapters)` answers whether one existing adapter already covers every
card request of a profile, so automatic mode can use it instead of drafting a new one (which would collide with
its bindings: 409 destination_overlap).

Matching rules. The gateway's own matcher is the authority; this is a conservative approximation, and when it
is unsure it does not match (a missed match only leads to a draft, whose deployment then reports the overlap):
- Only ENABLED bindings count (`enabled is True`).
- Host: equal ignoring case and one trailing dot. A binding host containing "*" never matches here.
- Method: equal ignoring case. A binding without a method (or with an empty one) never matches here: the kit's
  examples and the developer guide always name the method, and what the gateway does without one is unverified.
- Path: the request path (query and fragment removed) against the binding's `when.path` glob, with the same
  semantics as the generic reveal function's guard and adapter_draft's dotless globs: one trailing slash on
  either side is ignored, both must have the same number of "/" segments, and "*" matches any run of characters
  within ONE segment (never across "/"). The gateway may let "*" cross segments; this check is narrower on purpose.
- A binding's `adapter` may be an adapter ID, a name, or an object carrying `id` (else `name`). A name resolves
  only when exactly one listed adapter has it; an unresolvable reference is skipped.
- A card request without a usable host, method and path cannot be shown to be covered, so nothing matches.
Malformed binding and adapter rows are skipped.
"""

AMBIGUOUS = 'ambiguous'


def _text(value):
    return value if isinstance(value, str) else None


def _host(value):
    value = _text(value)
    if not value:
        return None
    value = value.strip().lower()
    if value.endswith('.'):
        value = value[:-1]
    return value or None


def _method(value):
    value = _text(value)
    return value.strip().upper() if value and value.strip() else None


def _request_path(value):
    value = _text(value)
    if not value:
        return None
    if '://' in value:  # A full URL: keep only its path.
        rest = value.split('://', 1)[1]
        value = '/' + rest.split('/', 1)[1] if '/' in rest else '/'
    value = value.split('?', 1)[0].split('#', 1)[0]
    return value if value.startswith('/') else None


def _without_trailing_slash(path):
    return path[:-1] if len(path) > 1 and path.endswith('/') else path


def _segment_matches(pattern, text):
    """'*' matches any run of characters inside one segment."""
    reach = [True] + [False] * len(text)
    for symbol in pattern:
        following = [False] * (len(text) + 1)
        if symbol == '*':
            seen = False
            for i in range(len(text) + 1):
                seen = seen or reach[i]
                following[i] = seen
        else:
            for i, character in enumerate(text):
                if reach[i] and character == symbol:
                    following[i + 1] = True
        reach = following
    return reach[len(text)]


def path_matches(glob, path):
    """The reveal guard's rule: same segment count, '*' within a segment, one trailing slash ignored."""
    glob, path = _text(glob), _request_path(path)
    if not glob or not glob.startswith('/') or path is None:
        return False
    want = _without_trailing_slash(glob).split('/')
    have = _without_trailing_slash(path).split('/')
    return len(want) == len(have) and all(_segment_matches(w, h) for w, h in zip(want, have))


def binding_matches(when, request):
    """Whether one binding's `when` covers one card request ({host, method, path})."""
    if not isinstance(when, dict) or not isinstance(request, dict):
        return False
    host, want_host = _host(request.get('host')), _host(when.get('host'))
    if not host or not want_host or '*' in want_host or host != want_host:
        return False
    method, want_method = _method(request.get('method')), _method(when.get('method'))
    if not method or not want_method or method != want_method:
        return False
    return path_matches(when.get('path'), request.get('path'))


def _usable_request(request):
    return (isinstance(request, dict) and _host(request.get('host')) and _method(request.get('method'))
            and _request_path(request.get('path')) is not None)


def _adapter_index(adapters):
    by_id, by_name = {}, {}
    for row in adapters or []:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']:
            continue
        attributes = row.get('attributes') if isinstance(row.get('attributes'), dict) else {}
        info = {'adapterId': row['id'], 'adapterName': _text(attributes.get('name')),
                'owner': _text(attributes.get('owner'))}
        by_id[row['id']] = info
        if info['adapterName']:
            by_name.setdefault(info['adapterName'], []).append(info)
    return by_id, by_name


def _resolve(reference, by_id, by_name):
    # The binding read shape is unverified: accept "AD…", a name, or an object carrying `id` (else `name`).
    if isinstance(reference, dict):
        reference = next((v for v in (reference.get('id'), reference.get('name')) if isinstance(v, str) and v), None)
    reference = _text(reference)
    if not reference:
        return None
    if reference in by_id:
        return by_id[reference]
    named = by_name.get(reference) or []
    return named[0] if len(named) == 1 else None


def matching_adapters(card_requests, bindings, adapters):
    """Every adapter whose enabled bindings cover all card requests, as
    [{'adapterId', 'adapterName', 'owner', 'bindingIds'}], sorted by name then ID. Empty when nothing matches."""
    requests = list(card_requests or [])
    if not requests or not all(_usable_request(r) for r in requests):
        return []
    by_id, by_name = _adapter_index(adapters)
    enabled = {}  # adapter ID -> [(binding ID, when)]
    for row in bindings or []:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']:
            continue
        attributes = row.get('attributes')
        if not isinstance(attributes, dict) or attributes.get('enabled') is not True:
            continue
        when = attributes.get('when')
        adapter = _resolve(attributes.get('adapter'), by_id, by_name)
        if adapter is None or not isinstance(when, dict):
            continue
        enabled.setdefault(adapter['adapterId'], []).append((row['id'], when))
    found = []
    for adapter_id, rows in enabled.items():
        used = set()
        for request in requests:
            hits = [binding_id for binding_id, when in rows if binding_matches(when, request)]
            if not hits:
                break
            used.update(hits)
        else:
            found.append({**by_id[adapter_id], 'bindingIds': sorted(used)})
    return sorted(found, key=lambda a: (a['adapterName'] or '', a['adapterId']))


def existing_adapter(card_requests, bindings, adapters):
    """The one existing adapter that covers every card request: {'adapterId', 'adapterName', 'owner',
    'bindingIds'}; 'ambiguous' when more than one does (see matching_adapters for which); None otherwise."""
    found = matching_adapters(card_requests, bindings, adapters)
    if not found:
        return None
    return found[0] if len(found) == 1 else AMBIGUOUS
