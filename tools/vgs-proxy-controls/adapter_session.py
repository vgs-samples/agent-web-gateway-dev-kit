"""A fresh session for an adapter: a running session cannot change its adapter or allowed hosts.

`fresh_session` reuses the helper's journaled creation path (`Operations.create`); it never
posts to /reveal-sessions itself. The new session carries the same card as the session the
capture came from, with fresh aliases (never a cached CVC), the union of the old and new
allowed hosts, and the adapter.

The card source is reproduced only when that is provably safe:
- the old session was created by this helper from the private tokenizer (its journal
  fingerprint is recomputed and must match), and the tokenizer is running: the tokenizer
  issues fresh aliases for the card it holds; else
- the kit wrapper created the old session (`kit_wrapper` names the kit's `awg` script, a regular
  file and not a symlink; `<sid>.json` is saved; no helper journal record names the session) and
  the session holds a card number: `awg session [--adapter AD…] <hosts>` runs again as an argument
  list (no shell, stdin closed, output kept private). It stores a fresh public test card by
  construction, so no card metadata is needed. A browsing (text) session is refused. A session made
  through an egress proxy is recreated through the same one: AWG_EGRESS is inherited, or set for the
  child to the saved proxy whose settings match; if none matches, the wrapper is not run; else
- the caller supplies `fresh_test_card`, a callable that stores the public VGS test card and
  returns fresh aliases, and the old session's saved metadata shows that test card.
Otherwise the result is `failed` with what to create by hand in the Control Panel.

Results never contain stand-ins, aliases or proxy credentials.
"""
import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import time
import uuid
from datetime import date
from pathlib import Path

from session_operations import private_json, validate_card

MAX_HOSTS = 20
SESSION_ID = re.compile(r'RS[A-Za-z0-9]+')
ADAPTER_ID = re.compile(r'AD[A-Za-z0-9]+')
HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*')
TEST_CARD = {'bin': '411111', 'length': 16}  # the public VGS test card that ./awg stores
MAX_JOURNAL_FILES = 5000


PUBLIC_TEST_CARD = {'pan': '4111111111111111', 'cvc': '123'}  # the public VGS test card, as ./awg stores it


def _tokenizer_module():
    spec = importlib.util.spec_from_file_location('private_card_tokenizer',
                                                  Path(__file__).with_name('private-card-tokenizer.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def public_test_card_storer(catalog, today=None, tokenize=None):
    """A `fresh_test_card` callable: stores the public test card and returns its fresh aliases.

    It reuses the private tokenizer's `tokenize` (Cards API, then the alias API as ./awg does), so the
    aliases are validated the same way. Only the public test card is ever stored; never in Live.
    """
    client = catalog.client
    environment = getattr(client, 'environment', None) or getattr(catalog, 'environment', 'dev')
    if environment == 'live':
        raise ValueError('The test card is stored only outside Live')

    def store():
        year = ((today or date.today()).year + 3) % 100
        supplied = {**PUBLIC_TEST_CARD, 'exp_month': 12, 'exp_year': year}
        run = tokenize or _tokenizer_module().tokenize
        for method in ('cards', 'aliases'):
            try:
                return run(client, dict(supplied), method)['card']
            except Exception:
                continue
        raise ValueError('Could not store the VGS test card through the Cards API or the alias API')

    return store


def _result(status, message, sid=None, hosts=(), rid=None):
    return {'status': status, 'sessionId': sid, 'allowedHosts': list(hosts), 'message': message, 'requestId': rid}


def _read(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _attributes(document):
    attrs = ((document or {}).get('data') or {}).get('attributes')
    return attrs if isinstance(attrs, dict) else None


def request_id(tenant, session_id, adapter, hosts):
    """Deterministic UUID-shaped ID: a repeat finds the same job instead of creating a second session."""
    digest = hashlib.sha256(json.dumps(['adapter-session', tenant, session_id, adapter, list(hosts)]).encode()).digest()
    return str(uuid.UUID(bytes=digest[:16]))


def _normalize(hosts):
    out = []
    for host in hosts:
        if not isinstance(host, str):
            raise ValueError('Invalid hostname')
        host = host.lower().rstrip('.')
        if len(host) > 253 or not HOST.fullmatch(host):
            raise ValueError(f'"{host[:80]}" is not an exact hostname')
        if host not in out:
            out.append(host)
    return out


def _old_session(operations, catalog, sid):
    """(request attributes or None, response attributes or None) saved on this machine. Values stay local."""
    request = _attributes(_read(Path(operations.directory) / (sid + '.request.json')))
    saved = catalog.saved(sid)
    response = _attributes(_read(saved)) if saved else None
    return request, response


def _tokenizer_job(operations, sid, request):
    """True when this helper created the old session from the private tokenizer (fingerprint recomputed)."""
    journal = Path(operations.directory) / '.proxy-control-operations'
    try:
        files = sorted(journal.glob('*.json'))[:MAX_JOURNAL_FILES]
    except OSError:
        return False
    hosts = list((request or {}).get('allowed_hosts') or [])
    adapter = (request or {}).get('adapter') or ''
    for path in files:
        record = _read(path)
        if not record or record.get('sessionId') != sid or record.get('status') != 'complete':
            continue
        options = {'requestId': record.get('requestId'), 'source': 'tokenizer', 'allowedHosts': hosts,
                   'adapter': adapter, 'card': None}
        expected = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()
        if record.get('fingerprint') == expected:
            return True
    return False


def _card_meta(attrs):
    cards = (attrs or {}).get('cards')
    if not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], dict):
        return None
    number = cards[0].get('number')
    if not isinstance(number, dict):
        return None
    return {'bin': number.get('bin'), 'length': number.get('length')}


def _tokenizer_ready(operations):
    socket_path = getattr(operations, 'tokenizer_socket', None)
    return bool(socket_path and Path(socket_path).exists())


def _wrapper_journal(operations, rid):
    return Path(operations.directory) / '.adapter-session-wrapper' / (rid + '.json')


def _wrapper_usable(kit_wrapper):
    if not isinstance(kit_wrapper, (str, Path)) or not str(kit_wrapper):
        return False
    path = Path(kit_wrapper)
    try:
        return path.is_absolute() and not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _helper_created(operations, sid):
    """True when any helper journal record names this session: the helper made it, not the wrapper."""
    journal = Path(operations.directory) / '.proxy-control-operations'
    try:
        files = sorted(journal.glob('*.json'))[:MAX_JOURNAL_FILES]
    except OSError:
        return False
    return any((_read(path) or {}).get('sessionId') == sid for path in files)


def _wrapper_origin(catalog, operations, sid, kit_wrapper):
    """The old session was created by the kit wrapper: saved <sid>.json, and no helper journal names it."""
    if not _wrapper_usable(kit_wrapper):
        return False
    saved = catalog.saved(sid)
    try:
        if not saved or not Path(saved).is_file():
            return False
    except OSError:
        return False
    return not _helper_created(operations, sid)


def _has_card_number(response):
    """Whether the saved session holds a card number stand-in. Reads formats only, never values."""
    attrs = response or {}
    for key in ('session_aliases', 'tokens'):
        rows = attrs.get(key)
        if isinstance(rows, list) and any(isinstance(r, dict) and r.get('format') == 'card_number' for r in rows):
            return True
    return False


WRAPPER_FAILED = ('The kit could not create the session; no session was created. The reason is in the kit\'s '
                  'private helper log (the error output of ./awg session). Fix it, then adapt again.')
WRAPPER_UNKNOWN = ('The kit has not confirmed the new session. Refresh the session list before trying again; this '
                   'request will not be resubmitted.')
SESSION_ID_IN_OUTPUT = re.compile(r'"id"\s*:\s*"(RS[A-Za-z0-9]+)"')


def _wrapper_recorded(journal, label, hosts, rid):
    """The recorded outcome, or None when the last attempt certainly created nothing and may run again."""
    record = _read(journal) or {}
    sid = record.get('sessionId')
    if record.get('status') == 'created' and isinstance(sid, str) and SESSION_ID.fullmatch(sid):
        return _result('created', f'Created session {sid} with {label} and {len(hosts)} allowed host(s) through '
                                  'the kit. Route the browser through it.', sid, hosts, rid)
    if record.get('status') == 'failed':
        return None
    return _result('unknown', WRAPPER_UNKNOWN, hosts=hosts, rid=rid)


EGRESS_UNKNOWN = ('The original session sent its traffic through an egress proxy, and the kit could not tell which '
                  'saved proxy it was, so no session was created. Start ./awg adapt with AWG_EGRESS set to that '
                  'proxy\'s name, then adapt again.')


def _egress_environment(operations, request, response, environ, egress_file=None):
    """(environment for the wrapper or None to inherit, failure message or None). Never returns proxy details.

    A session made with an egress proxy must be recreated through the same one: the wrapper reads AWG_EGRESS.
    """
    used = (request or {}).get('egress_proxy_settings') or (response or {}).get('egress_proxy_settings')
    if not used:
        return None, None
    if (environ.get('AWG_EGRESS') or '').strip():
        return None, None  # Inherited from ./awg adapt: the wrapper uses it as it did for the original session.
    saved = (request or {}).get('egress_proxy_settings')
    try:
        from session_form import validate_egress
        from egress_profiles import EgressProfiles
        wanted = validate_egress({k: v for k, v in saved.items()})
        profiles = EgressProfiles(egress_file or Path(operations.directory).parent / '.proxy-controls-egress.json')
        with profiles.locked():
            rows = profiles._read()
        names = [row['name'] for row in rows if row['proxy'] == wanted]
    except Exception:
        names = []
    if len(names) != 1:
        return None, EGRESS_UNKNOWN
    return {**environ, 'AWG_EGRESS': names[0]}, None


EGRESS_MISMATCH = ('The original session used a different egress proxy than the one loaded in the panel, so no '
                   'session was created. Load that proxy in the panel (or start ./awg adapt with AWG_EGRESS set to '
                   'it), then adapt again.')


def _egress_mismatch(operations, request, response):
    """True when the original session used an egress proxy and the helper path would use another (or none)."""
    used = (request or {}).get('egress_proxy_settings') or (response or {}).get('egress_proxy_settings')
    if not used:
        return False
    try:
        from session_operations import load_egress
        loaded = load_egress(getattr(operations, 'egress_file', None))
    except Exception:
        return True
    if not loaded or not isinstance(used, dict):
        return True

    def normal(proxy):
        return {'scheme': proxy.get('scheme'), 'hostname': str(proxy.get('hostname') or '').lower().rstrip('.'),
                'port': proxy.get('port'), 'username': proxy.get('username') or None,
                'password': proxy.get('password') or None}
    old, new = normal(used), normal(loaded)
    # A saved response may omit credentials; compare every field the original session shows.
    return any(old[key] != new[key] for key in old if old[key] is not None or key in ('scheme', 'hostname', 'port'))


def _card_journal(operations, rid):
    return Path(operations.directory) / '.adapter-session-card' / (rid + '.json')


def _run_wrapper(catalog, kit_wrapper, journal, adapter, hosts, label, rid, run, wrapper_timeout, env=None):
    """Create the session with the kit's own `awg session`, which stores a fresh public test card."""
    if adapter and not ADAPTER_ID.fullmatch(adapter):
        return _result('failed', 'Invalid adapter ID. No session was created.', hosts=hosts)
    if any(not isinstance(h, str) or len(h) > 253 or not HOST.fullmatch(h) for h in hosts):
        return _result('failed', 'Invalid hostname. No session was created.', hosts=hosts)
    command = [str(kit_wrapper), 'session'] + (['--adapter', adapter] if adapter else []) + \
              ([','.join(hosts)] if hosts else [])
    attempts = int((_read(journal) or {}).get('attempts') or 0) + 1
    # Journal before running: after a restart, a run that may have created a session is never repeated.
    private_json(journal, {'requestId': rid, 'status': 'running', 'attempts': attempts})
    try:
        # stderr is inherited: the wrapper's reasons go to the helper's private log. stdout is read for the ID only.
        completed = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=None, env=env,
                        text=True, timeout=wrapper_timeout, check=False, shell=False)
    except subprocess.TimeoutExpired:
        private_json(journal, {'requestId': rid, 'status': 'unknown', 'attempts': attempts})
        return _result('unknown', WRAPPER_UNKNOWN, hosts=hosts, rid=rid)
    except OSError:
        # The wrapper did not start, so nothing was created: a later call may try again.
        private_json(journal, {'requestId': rid, 'status': 'failed', 'attempts': attempts})
        return _result('failed', WRAPPER_FAILED, hosts=hosts, rid=rid)
    if completed.returncode != 0:
        if SESSION_ID_IN_OUTPUT.search(completed.stdout or ''):
            # It failed after VGS answered with a session: never run it again for this request.
            private_json(journal, {'requestId': rid, 'status': 'unknown', 'attempts': attempts})
            return _result('unknown', WRAPPER_UNKNOWN, hosts=hosts, rid=rid)
        private_json(journal, {'requestId': rid, 'status': 'failed', 'attempts': attempts})
        return _result('failed', WRAPPER_FAILED, hosts=hosts, rid=rid)
    ids = set(SESSION_ID_IN_OUTPUT.findall(completed.stdout or ''))
    sid = ids.pop() if len(ids) == 1 else None
    saved = catalog.saved(sid) if sid else None
    if not sid or not saved or not Path(saved).is_file():
        private_json(journal, {'requestId': rid, 'status': 'unknown'})
        return _result('unknown', WRAPPER_UNKNOWN, hosts=hosts, rid=rid)
    private_json(journal, {'requestId': rid, 'status': 'created', 'sessionId': sid})
    return _wrapper_recorded(journal, label, hosts, rid)


def fresh_session(catalog, session_id, *, adapter, allowed_hosts, fresh_test_card=None, kit_wrapper=None,
                  timeout=90.0, interval=0.5, sleep=time.sleep, monotonic=time.monotonic, run=subprocess.run,
                  wrapper_timeout=180.0, environ=None, egress_file=None):
    """Create (or find) the session for `adapter`. Returns status created | failed | unknown."""
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return _result('failed', 'Choose the session the capture came from.')
    if not isinstance(adapter, str) or (adapter and not ADAPTER_ID.fullmatch(adapter)):
        return _result('failed', 'The adapter ID must begin AD, or be empty for a session without an adapter.')
    label = f'adapter {adapter}' if adapter else 'no adapter'
    operations = catalog.operations
    tenant = getattr(catalog, 'tenant', None) or getattr(operations, 'tenant', '')
    request, response = _old_session(operations, catalog, session_id)
    old_hosts = (request or {}).get('allowed_hosts') or (response or {}).get('allowed_hosts')
    if request is None and response is None:
        return _result('failed', f'Session {session_id} is not saved on this machine. Create a session in the '
                                 f'Control Panel with {label} and the hosts it needs.')
    try:
        hosts = _normalize(list(old_hosts or []) + list(allowed_hosts or []))
    except (TypeError, ValueError) as error:
        return _result('failed', str(error).rstrip('.') + '. No session was created.')
    manual = (f'Create a session in the Control Panel with {label} and allowed hosts '
              f'{", ".join(hosts) or "(none)"}, using the same card with a fresh security code.')
    if len(hosts) > MAX_HOSTS:
        return _result('failed', f'The new session would need {len(hosts)} allowed hosts; a session allows '
                                 f'{MAX_HOSTS}. Remove hosts the checkout does not use, then create it in the '
                                 f'Control Panel with {label}. No session was created.', hosts=hosts)
    rid = request_id(tenant, session_id, adapter, hosts)

    def finish(status):
        state = status.get('status')
        if state == 'complete' and isinstance(status.get('sessionId'), str) and SESSION_ID.fullmatch(status['sessionId']):
            sid = status['sessionId']
            note = ''
            new_request = _attributes(_read(Path(operations.directory) / (sid + '.request.json')))
            old_card, new_card = _card_meta(request or response), _card_meta(new_request)
            if old_card and new_card and old_card != new_card:
                note = (' Its card differs from the original session\'s card (BIN or length); check the tokenizer '
                        'before testing.')
            return _result('created', f'Created session {sid} with {label} and {len(hosts)} allowed '
                                      f'host(s). Route the browser through it.{note}', sid, hosts, rid)
        if state == 'failed':
            error = status.get('error') if isinstance(status.get('error'), str) else ''
            return _result('failed', (error + ' ' if error else '') + manual, hosts=hosts, rid=rid)
        return _result('unknown', 'VGS has not confirmed the new session. Refresh the session list before trying '
                                  'again; this request will not be resubmitted.', hosts=hosts, rid=rid)

    def wait():
        deadline = monotonic() + timeout
        while True:
            try:
                status = operations.status(rid)
            except (OSError, ValueError, KeyError):
                return _result('unknown', 'The creation job could not be read. Refresh the session list before '
                                          'trying again; this request will not be resubmitted.', hosts=hosts, rid=rid)
            if status.get('status') != 'running' or monotonic() >= deadline:
                return finish(status)
            sleep(interval)

    # A repeat of the same request never creates a second session, and never stores another card.
    try:
        existing = operations.job_path(rid).exists()
    except (OSError, ValueError):
        existing = False
    if existing:
        return wait()
    journal = _wrapper_journal(operations, rid)
    if journal.exists():
        recorded = _wrapper_recorded(journal, label, hosts, rid)
        if recorded is not None:
            return recorded
    card_journal = _card_journal(operations, rid)
    if card_journal.exists():
        # A test card was stored for this request but no creation job followed: never store a second one.
        return _result('failed', 'A test card was already stored for this request, but the session was not '
                                 'created. ' + manual, hosts=hosts, rid=rid)

    test_card = _card_meta(request or response) == TEST_CARD
    if _tokenizer_job(operations, session_id, request):
        if not _tokenizer_ready(operations):
            return _result('failed', 'The original session used the private card tokenizer, which is not running. '
                                     'Start it, then try again. No session was created.', hosts=hosts)
        if _egress_mismatch(operations, request, response):
            return _result('failed', EGRESS_MISMATCH, hosts=hosts, rid=rid)
        options = {'requestId': rid, 'source': 'tokenizer', 'allowedHosts': hosts, 'adapter': adapter}
    elif _wrapper_origin(catalog, operations, session_id, kit_wrapper):
        # ./awg session always stores a fresh public test card, so running it again reproduces the source.
        if not _has_card_number(response):
            return _result('failed', f'Session {session_id} is a browsing session without a card, so there is no '
                                     'card to reproduce. Start a card session with ./awg start, capture the '
                                     'checkout again, then adapt. No session was created.', hosts=hosts)
        env, problem = _egress_environment(operations, request, response, os.environ if environ is None else environ,
                                            egress_file)
        if problem:
            return _result('failed', problem, hosts=hosts, rid=rid)
        return _run_wrapper(catalog, kit_wrapper, journal, adapter, hosts, label, rid, run, wrapper_timeout, env)
    elif fresh_test_card is not None and test_card:
        if _egress_mismatch(operations, request, response):  # checked before any card is stored
            return _result('failed', EGRESS_MISMATCH, hosts=hosts, rid=rid)
        # Journal the card step before storing: if creation then fails, a repeat stores no second card.
        private_json(card_journal, {'requestId': rid, 'status': 'storing-card'})
        try:
            card = fresh_test_card()
            card = {k: {p: v for p, v in card[k].items() if p != 'format'} for k in ('number', 'cvc')}
            validate_card(card, getattr(operations, 'environment', 'dev'))
            if {'bin': card['number'].get('bin'), 'length': card['number'].get('length')} != TEST_CARD:
                raise ValueError('not the test card')
        except Exception:
            return _result('failed', 'Could not store the VGS test card with fresh aliases. ' + manual, hosts=hosts)
        options = {'requestId': rid, 'source': 'aliases', 'allowedHosts': hosts, 'adapter': adapter, 'card': card}
    else:
        return _result('failed', 'The original session\'s card cannot be reproduced here with a fresh security '
                                 'code. ' + manual, hosts=hosts)
    try:
        operations.create(options)
    except ValueError as error:
        return _result('failed', str(error).rstrip('.') + '. No session was created.', hosts=hosts, rid=rid)
    except Exception:
        return _result('unknown', 'Session creation could not be confirmed. Refresh the session list before trying '
                                  'again; this request will not be resubmitted.', hosts=hosts, rid=rid)
    return wait()
