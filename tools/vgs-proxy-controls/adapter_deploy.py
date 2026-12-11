"""Deploy a drafted checkout adapter to a Sandbox tenant through the MCP gateway bridge.

Every remote call goes through the bridge's execute(), so each write inherits its
tenant check, attribute allowlist and durable journal. A write is sent only after a
fresh read showed it is needed. Request IDs are derived from the tenant and the
operation's content, so an interrupted run replays its journal instead of writing
twice; a replayed result is used only while the tenant still reflects it. An
unconfirmed write is never sent again automatically. Bindings are enabled only after
everything was read back, and a failed enable is undone. Nothing is sent to the
merchant and no payment is submitted or retried.
"""
from contextlib import contextmanager
import fnmatch
import hashlib
import json
from pathlib import Path
import re
import threading

from mcp_gateway import GatewayBridge, private_text, runtime_lock
from session_operations import private_json

DEPLOYABLE_ENVIRONMENTS = ('sandbox', 'dev')
AUTOMATIC_STYLES = ('default-swap', 'reveal')  # Client-side encryption always needs a hand-written function.
CAPTURE_ID = re.compile(r'CAP[a-f0-9]{32}')
SOURCE_FILE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}')
ADAPTER_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}')  # adapter_draft's own rule
BUSY_WAIT = 2.0  # seconds a panel or MCP call waits for a running adaptation before reporting busy
CLOSING = 'Stopped because the helper is closing.'
PAUSED = 'Stopped because watching was paused in the Control Panel.'


class StopSignal:
    """The workflow's shutdown Event combined with an optional Event for one automatic() call (Pause).

    Read-only: it never sets either Event. Its message says which one stopped the work.
    """
    def __init__(self, closing, paused=None):
        self.closing, self.paused = closing, paused

    def is_set(self):
        return self.closing.is_set() or (self.paused is not None and self.paused.is_set())

    @property
    def message(self):
        return CLOSING if self.closing.is_set() else PAUSED
BINDINGS = 'agent-gateway-adapter-destinations'
MAX_ATTEMPTS = 4  # a write whose recorded result no longer holds is tried again under a new request ID
# The invocation API answers 201 with status succeeded or failed (docs/reference/developer-guide.md).
INVOCATION_PASSED = {'succeeded'}
PAGE = 100


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sha256_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def request_id(tenant, *parts):
    identity = json.dumps(['adapter-deploy', tenant, *parts], sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


class Stop(Exception):
    """Ends the deployment with a reported status; never carries source or secrets."""
    def __init__(self, status, message, **details):
        super().__init__(message)
        self.status, self.message, self.details = status, message, details


class Ledger:
    """Adapter IDs this tool created, per tenant. A same-name adapter not listed here is never changed."""
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.data = {}
        if self.path and self.path.is_file() and not self.path.is_symlink():
            try:
                value = json.loads(self.path.read_text())
                self.data = value if isinstance(value, dict) else {}
            except ValueError:
                self.data = {}

    def owns(self, tenant, adapter_id):
        return adapter_id in (self.data.get(tenant) or [])

    def record(self, tenant, adapter_id):
        rows = self.data.setdefault(tenant, [])
        if adapter_id not in rows:
            rows.append(adapter_id)
            if self.path:
                private_json(self.path, self.data)


class Deployment:
    def __init__(self, execute, tenant, environment, bundle, enable, cancel=None, ledger=None, retry_unconfirmed=False):
        self.execute, self.tenant, self.environment = execute, tenant, environment
        self.bundle, self.enable, self.cancel = bundle, enable, cancel
        self.ledger = ledger if ledger is not None else Ledger()
        self.retry_unconfirmed = retry_unconfirmed
        self.result = {
            'status': 'in-progress', 'environment': environment, 'tenantId': tenant,
            'name': bundle.get('name'), 'style': bundle.get('style'),
            'destinations': [], 'functions': [], 'adapter': None, 'dryRuns': [], 'bindings': [],
            'readback': {}, 'rollback': [], 'merchantRequestsSent': 0, 'paymentRetried': False}
        self.created = {'bindings': [], 'adapter': [], 'functions': [], 'destinations': []}
        self.same_name = None

    # ------------------------------------------------------------ bridge calls

    def read_all(self, resource):
        """Every row, robust to an API that ignores limit/offset (documented only for reveal-sessions)."""
        rows, seen, offset = [], set(), 0
        while True:
            page = self.execute({'operation': 'read', 'tenantId': self.tenant, 'resource': resource,
                                 'limit': PAGE, 'offset': offset})
            data = page.get('data') if isinstance(page, dict) else None
            if not isinstance(data, list):
                raise Stop('needs-review', f'Could not list {resource}.')
            new = 0
            for row in data:
                key = row.get('id') if isinstance(row, dict) else None
                if not isinstance(row, dict) or (key is not None and key in seen):
                    continue
                if key is not None:
                    seen.add(key)
                rows.append(row)
                new += 1
            if len(data) < PAGE or not new:
                return rows  # A short page, or a page with nothing new: the parameters were ignored.
            offset += PAGE
            if offset > 100000:
                raise Stop('needs-review', f'Too many {resource} to compare safely.')

    def registry(self):
        """(host_pattern, action) pairs the tenant inherits. The registry's shape is not documented: parse tolerantly."""
        try:
            page = self.execute({'operation': 'read', 'tenantId': self.tenant, 'resource': 'agent-gateway-registry',
                                 'limit': PAGE, 'offset': 0})
        except Exception:
            return []
        data = page.get('data') if isinstance(page, dict) else None
        rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        found = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            attrs = row.get('attributes') if isinstance(row.get('attributes'), dict) else row
            items = [attrs] + [item for key in ('destinations', 'hosts', 'entries') if isinstance(attrs.get(key), list)
                               for item in attrs[key] if isinstance(item, dict)]
            for item in items:
                item = item.get('attributes') if isinstance(item.get('attributes'), dict) else item
                pattern = item.get('host_pattern') or item.get('host') or item.get('pattern')
                if isinstance(pattern, str) and pattern and isinstance(item.get('action'), str):
                    found.append((pattern, item['action']))
        return found

    def read_one(self, resource, rid):
        return self.execute({'operation': 'read', 'tenantId': self.tenant, 'resource': resource, 'id': rid})['data']

    def holds(self, resource, rid=None, attributes=None):
        """A check that the tenant still reflects a recorded write: the resource exists with these attributes,
        compared in normalized form (the API need not echo exactly what was sent)."""
        def check(data):
            target = rid or (data or {}).get('id')
            try:
                got = self.read_one(resource, target).get('attributes', {})
            except Exception:
                return False  # Gone (404) or unreadable: the recorded result no longer holds.
            return all(same_attribute(resource, key, got.get(key), value) for key, value in (attributes or {}).items())
        return check

    def write(self, label, operation, resource, attributes, rid=None, holds=None, cancellable=True, on_stale='retry'):
        """Send one write that a fresh read showed is needed.

        A journaled result is reused only while `holds` confirms the tenant still reflects it; otherwise, and after
        a rejection, a new attempt goes out under a new request ID. An unconfirmed write is never sent again unless
        the caller opted in (retry_unconfirmed, manual paths only).
        """
        for attempt in range(MAX_ATTEMPTS):
            parts = [operation, resource, rid, attributes] + (['attempt', attempt] if attempt else [])
            value = {'operation': operation, 'tenantId': self.tenant, 'resource': resource, 'id': rid,
                     'attributes': attributes, 'requestId': request_id(self.tenant, *parts)}
            if cancellable and self.cancel is not None and self.cancel.is_set():
                # Checked before every write; a write already sent completes and stays journaled.
                raise Stop('cancelled', getattr(self.cancel, 'message', CLOSING), step=label)
            outcome = self.execute(value)
            status, replayed = outcome.get('status'), outcome.get('replayed')
            details = {'step': label, 'requestId': value['requestId']}
            if outcome.get('httpStatus'):
                details['httpStatus'] = outcome['httpStatus']
            if status == 'completed':
                data = outcome['result']['data']
                if not replayed or holds is None or holds(data):
                    return data
                if on_stale == 'stop':
                    raise Stop('needs-review', f'{label} was recorded as done, but the tenant does not show it. Which '
                               'version a read reflects is unverified, so nothing more was written; inspect it in the '
                               'tenant.', **details)
                continue  # Recorded as done, but the tenant no longer shows it (for example after a rollback).
            if status == 'rejected':
                if replayed:
                    continue  # Nothing was written then; the cause may have been fixed since.
                conflict = (' It conflicts with an existing resource, for example an enabled binding on an overlapping '
                            'route (destination_overlap).' if outcome.get('httpStatus') == 409 else '')
                raise Stop('rejected', f'VGS rejected {label}.{conflict} Nothing after it was attempted.', **details)
            if replayed and self.retry_unconfirmed:
                continue  # The developer opted in, and the fresh read showed the change is still missing.
            raise Stop('unconfirmed', f'{label} was not confirmed{" earlier" if replayed else ""}, and it is not sent '
                       'again automatically. Inspect the tenant first; if the change is missing, deploy again with '
                       'retry_unconfirmed.', **details)
        raise Stop('needs-review', f'{label} did not hold after {MAX_ATTEMPTS} attempts. Inspect the tenant.', step=label)

    # ------------------------------------------------------------ steps

    def preflight(self, name):
        """Read-only, before the first write: a same-name adapter this tool did not create is never touched."""
        rows = [row for row in self.read_all('agent-gateway-adapters')
                if row.get('attributes', {}).get('name') == name and row['attributes'].get('owner', 'tenant') == 'tenant']
        if len(rows) > 1:
            raise Stop('needs-review', f'More than one adapter is named {name}. Draft again with another name.',
                       nameConflict=name)
        if rows and not self.ledger.owns(self.tenant, rows[0].get('id')):
            raise Stop('needs-review', f'An adapter named {name} already exists in this tenant and was not created by '
                       'this tool. Draft again with another name.', nameConflict=name)
        self.same_name = rows[0] if rows else None

    def destination_match(self, host, rows):
        """The row to reuse for a host (exact before wildcard), or None; a matching block stops the deploy."""
        matches = [row for row in rows if fnmatch.fnmatchcase(host, row.get('attributes', {}).get('host_pattern', ''))]
        if any(row['attributes'].get('action') == 'block' for row in matches):
            raise Stop('blocked', f'An existing destination blocks {host}. It was left unchanged; review it in the tenant.',
                       host=host)
        exact = [row for row in matches if row['attributes'].get('host_pattern') == host]
        return exact[0] if exact else (matches[0] if matches else None)

    def destinations(self, steps):
        resource = 'agent-gateway-destinations'
        existing = self.read_all(resource)
        inherited = self.registry()
        for step in steps:
            host, action = step.get('host'), step.get('action', 'guarded')
            chosen = self.destination_match(host, existing)
            if chosen:
                self.result['destinations'].append({'host': host, 'id': chosen.get('id'), 'outcome': 'reused',
                    'hostPattern': chosen['attributes'].get('host_pattern'), 'action': chosen['attributes'].get('action')})
                continue
            # A registry destination the tenant inherits is used as it is: a tenant-level guarded destination
            # must never override an inherited trust. An inherited block stops the deploy.
            covering = [(pattern, kind) for pattern, kind in inherited if fnmatch.fnmatchcase(host, pattern)]
            if any(kind == 'block' for _, kind in covering):
                raise Stop('blocked', f'A registry destination blocks {host}. Nothing was changed.', host=host)
            if covering:
                pattern, kind = next(((p, k) for p, k in covering if p == host), covering[0])
                self.result['destinations'].append({'host': host, 'id': None, 'outcome': 'inherited',
                                                    'hostPattern': pattern, 'action': kind})
                continue
            try:
                data = self.write(f'destination {host}', 'create', resource, {'host_pattern': host, 'action': action},
                                  holds=self.holds(resource))
            except Stop as stop:
                if stop.status != 'rejected' or stop.details.get('httpStatus') != 409:
                    raise
                # 409 destination_exists: the proven registration path accepts it. Re-read and reuse the match.
                chosen = self.destination_match(host, self.read_all(resource))
                if not chosen:
                    raise
                self.result['destinations'].append({'host': host, 'id': chosen.get('id'), 'outcome': 'reused',
                    'hostPattern': chosen['attributes'].get('host_pattern'), 'action': chosen['attributes'].get('action')})
                continue
            self.created['destinations'].append(data['id'])
            self.result['destinations'].append({'host': host, 'id': data['id'], 'outcome': 'created',
                                                'hostPattern': host, 'action': action})

    def functions(self, steps):
        existing = self.read_all('functions')
        sources = self.bundle.get('sources') or {}
        ids = {}
        for step in steps:
            key, point = step.get('key'), step.get('extension_point')
            text = sources.get(step.get('file'))
            digest = sha256_text(text)
            reuse = [row for row in existing
                     if row.get('attributes', {}).get('extension_point') == point
                     and stored_sha256(row.get('attributes', {})) == digest]
            if reuse:
                fid, outcome = reuse[0]['id'], 'reused'
            else:
                attrs = {'name': step.get('name') or f"{self.bundle.get('name')}: {key}", 'language': 'larky',
                         'source': text, 'extension_point': point}
                if isinstance(step.get('inputs'), list):
                    attrs['inputs'] = step['inputs']
                data = self.write(f'function {key}', 'create', 'functions', attrs, holds=self.holds('functions'))
                stored = stored_sha256(data.get('attributes', {}))
                if stored and stored != digest:
                    raise Stop('needs-review', f'VGS stored different source for function {key}.', step=f'function {key}')
                fid, outcome = data['id'], 'created'
                self.created['functions'].append(fid)
            ids[key] = fid
            self.result['functions'].append({'key': key, 'id': fid, 'sha256': digest,
                                             'extensionPoint': point, 'outcome': outcome})
        return ids

    def adapter(self, name, function_ids):
        resource = 'agent-gateway-adapters'
        row = self.same_name  # Found by the preflight, and created by this tool.
        if row:
            attrs = row.get('attributes', {})
            if function_id_list(attrs.get('functions')) == function_ids:
                info = {'id': row['id'], 'name': name, 'version': adapter_version(attrs), 'outcome': 'reused'}
            else:
                # Which version a GET reflects is unverified: if a recorded version write does not show, never add
                # further versions on a replay; stop for review instead.
                data = self.write(f'adapter {name} version', 'version', resource, {'functions': function_ids},
                                  rid=row['id'], holds=self.holds(resource, row['id'], {'functions': function_ids}),
                                  on_stale='stop')
                info = {'id': row['id'], 'name': name, 'version': adapter_version(data.get('attributes', {})),
                        'outcome': 'versioned', 'previousVersion': adapter_version(attrs)}
        else:
            data = self.write(f'adapter {name}', 'create', resource, {'name': name, 'functions': function_ids},
                              holds=self.holds(resource))
            self.ledger.record(self.tenant, data['id'])  # Right after the create completes.
            self.created['adapter'].append(data['id'])
            info = {'id': data['id'], 'name': name, 'version': adapter_version(data.get('attributes', {})),
                    'outcome': 'created'}
        self.result['adapter'] = info
        if info['version'] is None:
            # A binding always pins a version. Read the adapter once more before giving up.
            try:
                info['version'] = adapter_version(self.read_one(resource, info['id']).get('attributes', {}))
            except Exception:
                info['version'] = None
            if info['version'] is None:
                raise Stop('needs-review', f'The version of adapter {name} could not be read, so no binding was created. '
                           'Inspect the adapter in the tenant.', step=f'adapter {name}')
        return info

    def dry_runs(self, function_steps, ids):
        fixtures = [f for f in self.bundle.get('fixtures') or [] if isinstance(f, dict) and f.get('expect') == 'passthrough']
        for step in function_steps:
            key, point = step['key'], step['extension_point']
            phase = 'request' if point == 'route.request' else 'response'
            chosen = [f for f in fixtures if isinstance(f.get(phase), dict) and f.get('function', key) == key]
            for fixture in chosen:
                attrs = {phase: fixture[phase]}
                if isinstance(fixture.get('inputs'), dict):
                    attrs['inputs'] = fixture['inputs']
                data = self.write(f'dry run {key}', 'dry_run', 'functions', attrs, rid=ids[key])
                status = data.get('attributes', {}).get('status')
                row = {'function': key, 'fixture': fixture.get('name'), 'invocationId': data.get('id'),
                       'invocationStatus': status if isinstance(status, str) else None}
                self.result['dryRuns'].append(row)
                if status not in INVOCATION_PASSED:
                    word = status if isinstance(status, str) and re.fullmatch(r'[a-z_-]{1,30}', status) else 'unknown'
                    raise Stop('dry-run-failed', f'The dry run of function {key} returned status {word}, not succeeded. '
                               'No binding was created; reproduce it with local Larky tests before deploying again.',
                               step=f'dry run {key}')

    def bindings(self, steps, adapter, ids):
        """Create or update bindings, never enabling one here: enabling waits until everything was read back."""
        existing = [row for row in self.read_all(BINDINGS)
                    if reference_id(row.get('attributes', {}).get('adapter')) in (adapter['id'], adapter['name'])]
        for step in steps:
            key, when = step.get('key'), step.get('when')
            functions = [{'id': ids[step['function']], 'inputs': step.get('inputs') or {}}]
            same = [row for row in existing if normal_when(row['attributes'].get('when')) == normal_when(when)]
            if len(same) > 1:
                raise Stop('needs-review', f'More than one binding of this adapter matches binding {key}.')
            if same:
                row = same[0]
                attrs = row['attributes']
                changes = {}
                # Normalized comparisons: a cosmetic difference in the API's echo never causes a PATCH.
                if not same_attribute(BINDINGS, 'adapter_version', attrs.get('adapter_version'), adapter['version']):
                    changes['adapter_version'] = adapter['version']
                if not same_attribute(BINDINGS, 'functions', attrs.get('functions'), functions):
                    changes['functions'] = functions
                if not changes:
                    self.result['bindings'].append({'key': key, 'id': row['id'], 'when': when,
                                                    'enabled': attrs.get('enabled') is True, 'outcome': 'reused'})
                    continue
                self.write(f'binding {key} update', 'update', BINDINGS, changes, rid=row['id'],
                           holds=self.holds(BINDINGS, row['id'], changes))
                self.result['rollback'].append({'method': 'PATCH', 'path': f'/{BINDINGS}/' + row['id'],
                                                'attributes': {k: attrs.get(k) for k in changes}})
                self.result['bindings'].append({'key': key, 'id': row['id'], 'when': when,
                    'enabled': attrs.get('enabled') is True, 'outcome': 'updated',
                    'expected': {**{k: attrs.get(k) for k in ('adapter_version', 'functions')}, **changes}})
                continue
            attrs = {'adapter': adapter['id'], 'enabled': False, 'when': when, 'functions': functions}
            if adapter['version'] is not None:
                attrs['adapter_version'] = adapter['version']
            try:
                data = self.write(f'binding {key}', 'create', BINDINGS, attrs, holds=self.holds(BINDINGS))
            except Stop as stop:
                wildcard = next((row['hostPattern'] for row in self.result['destinations']
                                 if row['host'] == when['host'] and row['hostPattern'] != when['host']), None)
                if stop.status == 'rejected' and wildcard:
                    # Never created or changed automatically: an exact destination would shadow the existing one.
                    stop.message += (f' The host is covered only by the wildcard destination {wildcard}; an exact '
                                     'destination may be required, and none was created. Whether bindings accept a '
                                     'wildcard-covered host is unverified.')
                raise
            self.created['bindings'].append(data['id'])
            self.result['bindings'].append({'key': key, 'id': data['id'], 'when': when, 'enabled': False,
                                            'outcome': 'created', 'expected': attrs})

    def readback(self, adapter):
        destinations_ok = True
        for row in self.result['destinations']:
            if row['outcome'] == 'inherited':
                continue  # From the registry: there is no tenant resource to read by id.
            got = self.read_one('agent-gateway-destinations', row['id']).get('attributes', {})
            if got.get('host_pattern') != row['hostPattern'] or got.get('action') == 'block':
                destinations_ok = False
        functions_ok = all(stored_sha256(self.read_one('functions', row['id']).get('attributes', {})) == row['sha256']
                           for row in self.result['functions'])
        if adapter is None:
            self.result['readback'] = {'destinations': destinations_ok}
            return destinations_ok
        attrs = self.read_one('agent-gateway-adapters', adapter['id']).get('attributes', {})
        wanted = [row['id'] for row in self.result['functions']]
        adapter_ok = bool(wanted) and set(wanted) <= set(function_id_list(attrs.get('functions')))
        bindings_ok = True
        for row in self.result['bindings']:
            got = self.read_one(BINDINGS, row['id']).get('attributes', {})
            expected = row.get('expected') or {}
            if normal_when(got.get('when')) != normal_when(row['when']) or not all(
                    same_attribute(BINDINGS, k, got.get(k), v) for k, v in expected.items() if k != 'adapter'):
                bindings_ok = False
        self.result['readback'] = {'destinations': destinations_ok, 'functions': functions_ok,
                                   'adapter': adapter_ok, 'bindings': bindings_ok}
        for row in self.result['bindings']:
            row.pop('expected', None)
        return destinations_ok and functions_ok and adapter_ok and bindings_ok

    def enable_bindings(self):
        """Enable each binding that is not enabled yet and read it back. On any failure, undo this run's enables."""
        turned_on = []
        try:
            for row in self.result['bindings']:
                if row['enabled']:
                    continue
                self.write(f"enable binding {row['key']}", 'update', BINDINGS, {'enabled': True}, rid=row['id'],
                           holds=self.holds(BINDINGS, row['id'], {'enabled': True}))
                turned_on.append(row)
                if self.read_one(BINDINGS, row['id']).get('attributes', {}).get('enabled') is not True:
                    raise Stop('needs-review', f"Binding {row['key']} did not read back as enabled.",
                               step=f"enable binding {row['key']}")
                row['enabled'] = True
        except Exception as error:
            reverted, still = self.revert(turned_on)
            note = (' Bindings enabled by this run were turned off again.' if reverted and not still else '') + (
                f" Turning off {', '.join(still)} could not be confirmed; disable them in the tenant." if still else '')
            if isinstance(error, Stop):
                error.message += note
                raise
            raise Stop('stopped', 'A gateway call failed while enabling bindings.' + note) from None

    def revert(self, rows):
        """Best effort, never cancelled: turn off bindings this run enabled (they were disabled before it)."""
        reverted, still = [], []
        for row in rows:
            try:
                self.write(f"disable binding {row['key']}", 'update', BINDINGS, {'enabled': False}, rid=row['id'],
                           holds=self.holds(BINDINGS, row['id'], {'enabled': False}), cancellable=False)
                off = self.read_one(BINDINGS, row['id']).get('attributes', {}).get('enabled') is False
            except Exception:
                off = False
            (reverted if off else still).append(row['id'])
            row['enabled'] = not off
        self.result['reverted'], self.result['stillEnabled'] = reverted, still
        return reverted, still

    def run(self, by_step, name):
        self.result['name'] = name
        if by_step['function']:
            self.preflight(name)
        self.destinations(by_step['destination'])
        adapter = None
        if by_step['function']:
            ids = self.functions(by_step['function'])
            adapter = self.adapter(name, [ids[op['key']] for op in by_step['function']])
            self.dry_runs(by_step['function'], ids)
            self.bindings(by_step['binding'], adapter, ids)
        verified = self.readback(adapter)
        hosts = (self.bundle.get('session') or {}).get('allowed_hosts') or []
        self.result['session'] = {'adapter': adapter['id'] if adapter else None, 'allowed_hosts': list(hosts)}
        if not verified:
            self.result.update(status='needs-review', message='Readback did not match the requested configuration. '
                               'Nothing was enabled; make no further changes before reviewing it.')
            return
        if self.enable and adapter:
            self.enable_bindings()
        enabled = bool(self.result['bindings']) and all(row['enabled'] for row in self.result['bindings'])
        self.result.update(
            status='deployed',
            message='Deployed and read back. ' + ('' if not adapter else 'Bindings are enabled. ' if enabled else
                    'Bindings are disabled; enable them when the developer approves. ') +
                    'Create a fresh session with this adapter and allowed hosts: a running session keeps its own. '
                    'No payment was submitted.')


def reference_id(value):
    """An id from a plain id or an object carrying one."""
    return value.get('id') if isinstance(value, dict) else value


def function_id_list(value):
    """Adapter functions as a list of ids, whether the API returns ids or objects carrying an id."""
    return [reference_id(item) for item in value if isinstance(reference_id(item), str)] if isinstance(value, list) else []


def normal_when(value):
    value = value if isinstance(value, dict) else {}
    return {'host': str(value.get('host') or '').lower(), 'method': str(value.get('method') or '').upper(),
            'path': value.get('path') or None}


def normal_functions(value):
    """Binding functions as (id, {input: (from, value)}); extra keys and key order are ignored."""
    rows = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            return None
        inputs = item.get('inputs') if isinstance(item.get('inputs'), dict) else {}
        rows.append((reference_id(item.get('id')),
                     {name: json.dumps([spec.get('from'), spec.get('value')] if isinstance(spec, dict) else [None, spec],
                                       sort_keys=True) for name, spec in inputs.items()}))
    return rows


def same_attribute(resource, key, got, want):
    """Compare what the API returned with what was sent, tolerant of echo differences."""
    if key == 'when':
        return normal_when(got) == normal_when(want)
    if key == 'adapter_version':
        return got is not None and want is not None and str(got) == str(want)
    if key == 'functions' and resource == BINDINGS:
        return normal_functions(got) == normal_functions(want)
    if key == 'functions':
        return function_id_list(got) == function_id_list(want)
    if key == 'enabled':
        return (got is True) == (want is True)
    return got == want


def stored_sha256(attributes):
    value = attributes.get('sha256')
    if isinstance(value, str) and value:
        return value
    source = attributes.get('source')
    return sha256_text(source) if isinstance(source, str) else None


def adapter_version(attributes):
    for key in ('version', 'latest_version'):
        if isinstance(attributes.get(key), int):
            return attributes[key]
    return None


def plan(bundle):
    """Validate every step before the first write; a malformed step must never surface after resources exist."""
    operations = [op for op in bundle.get('operations') or [] if isinstance(op, dict)]
    by_step = {kind: [op for op in operations if op.get('step') == kind]
               for kind in ('destination', 'function', 'adapter', 'binding')}
    names = [op.get('name') for op in by_step['adapter'] if op.get('name')]
    name = names[0] if names else bundle.get('name')
    for step in by_step['destination']:
        if not isinstance(step.get('host'), str) or not step['host'] or step.get('action', 'guarded') not in ('trust', 'guarded'):
            raise ValueError('The bundle has an invalid destination step.')
    if not by_step['function']:
        # Default replacement needs only the hosts: no function, adapter or binding.
        if by_step['binding'] or by_step['adapter'] or not by_step['destination']:
            raise ValueError('The bundle has bindings without functions, or nothing to deploy.')
        return by_step, name
    if not isinstance(name, str) or not name.strip() or not by_step['binding']:
        raise ValueError('The bundle needs an adapter name, at least one function and one binding.')
    keys = [op.get('key') for op in by_step['function']]
    if len(set(keys)) != len(keys) or not all(isinstance(key, str) and key for key in keys):
        raise ValueError('Function keys in the bundle must be unique names.')
    sources = bundle.get('sources') or {}
    fixtures = [f for f in bundle.get('fixtures') or [] if isinstance(f, dict) and f.get('expect') == 'passthrough']
    for step in by_step['function']:
        point = step.get('extension_point')
        if point not in ('route.request', 'route.response') or not isinstance(sources.get(step.get('file')), str):
            raise ValueError(f"Function {step['key']} has an invalid phase or a missing source file.")
        phase = 'request' if point == 'route.request' else 'response'
        if not any(isinstance(f.get(phase), dict) and f.get('function', step['key']) == step['key'] for f in fixtures):
            raise ValueError(f"No passthrough fixture covers function {step['key']}. Add one with a {phase!r} to "
                             'bundle.json (a dry run cannot reveal, so only passthrough fixtures are run).')
    for step in by_step['binding']:
        when = step.get('when')
        # The binding key names the binding; its function is named explicitly.
        if step.get('function') not in keys or not isinstance(when, dict) or not isinstance(when.get('host'), str):
            raise ValueError(f"Binding {step.get('key')} must name one of the bundle's functions and a host.")
        if step.get('inputs') is not None and not isinstance(step['inputs'], dict):
            raise ValueError(f"Binding {step.get('key')} has invalid inputs.")
    return by_step, name


def unfinished(bundle):
    """Unresolved items: the draft's own list, plus TODO markers still in the sources as they are now."""
    items = list(bundle.get('unresolved') or [])
    try:
        from adapter_draft import unresolved_sources
    except ImportError:
        return items
    todo = unresolved_sources(bundle.get('sources') or {})
    if bundle.get('style') == 'encrypt-capture':
        # The draft lists exactly the scaffold's markers; once the files are complete, so is the bundle.
        return todo
    return items + todo


def unfinished_text(bundle):
    return [str(u.get('what') if isinstance(u, dict) else u)[:300] for u in unfinished(bundle)]


def deploy(execute, catalog, environment, bundle, *, enable=False, cancel=None, ledger=None, retry_unconfirmed=False):
    """Create or reuse destinations, functions, an adapter and bindings for a drafted bundle.

    `execute` is GatewayBridge.execute. Returns a result in the capture-repair style; raises ValueError when the
    bundle or environment is not deployable. Bindings are created disabled; with `enable` they are enabled only
    after everything was read back, and a failed enable is undone (`reverted`, `stillEnabled`).
    `cancel` is an optional threading.Event: once set, no further write is sent (status 'cancelled'); reverts still run.
    `ledger` lists the adapters this tool created; a same-name adapter outside it is never changed.
    `retry_unconfirmed` (manual paths only) allows a new attempt for a write recorded as unconfirmed.
    """
    if environment not in DEPLOYABLE_ENVIRONMENTS:
        raise ValueError('Adapter deployment is available only in Sandbox.')
    if not isinstance(bundle, dict):
        raise ValueError('Draft the adapter first.')
    pending = unfinished_text(bundle)
    if pending:
        listed = '; '.join(item[:160] for item in pending[:3] if item)
        raise ValueError('The draft has unresolved items, so nothing was deployed. Resolve them in the bundle and '
                         'test locally first' + (f': {listed}' if listed else '.'))
    if bundle.get('style') == 'no-card-traffic':
        raise ValueError('The capture shows no card traffic, so there is nothing to deploy.')
    if enable not in (True, False) or retry_unconfirmed not in (True, False):
        raise ValueError('enable and retry_unconfirmed must be true or false.')
    by_step, name = plan(bundle)
    job = Deployment(execute, catalog.tenant, environment, bundle, enable, cancel, ledger, retry_unconfirmed)
    try:
        job.run(by_step, name)
    except Stop as stop:
        job.result.update(status=stop.status, message=stop.message, **stop.details)
    except ValueError as error:
        # Bridge messages are fixed strings; they never contain source, tokens or response bodies.
        job.result.update(status='stopped', message=str(error))
    except Exception:
        job.result.update(status='stopped', message='A gateway call failed. Inspect the resources listed here before retrying.')
    for row in job.result['bindings']:
        row.pop('expected', None)
    # Undo in dependency order: bindings, then the adapter, then functions and destinations.
    job.result['rollback'] = job.result['rollback'] + [
        {'method': 'DELETE', 'path': f'/{resource}/{rid}'}
        for kind, resource in (('bindings', BINDINGS), ('adapter', 'agent-gateway-adapters'),
                               ('functions', 'functions'), ('destinations', 'agent-gateway-destinations'))
        for rid in reversed(job.created[kind])]
    if job.result['adapter'] and job.result['adapter'].get('outcome') == 'versioned':
        job.result['rollback'].append({'note': 'The adapter keeps its earlier version '
                                       f"{job.result['adapter'].get('previousVersion')}; repoint bindings to it to undo."})
    # Flat summaries for the Control Panel.
    rows = [('destination', r) for r in job.result['destinations']] + [('function', r) for r in job.result['functions']] + \
           ([('adapter', job.result['adapter'])] if job.result['adapter'] else []) + [('binding', r) for r in job.result['bindings']]
    job.result['created'] = [{'kind': kind, 'id': r.get('id')} for kind, r in rows if r.get('outcome') in ('created', 'versioned', 'updated')]
    job.result['reused'] = [{'kind': kind, 'id': r.get('id')} for kind, r in rows if r.get('outcome') == 'reused']
    job.result['bindingsEnabled'] = bool(job.result['bindings']) and all(r.get('enabled') is True for r in job.result['bindings'])
    return job.result


def snapshot_digest(capture_id, log):
    """A cheap identity for a recording in progress: never serializes the entries or their bodies.

    A finalized recording is identified by the SHA-256 of its file instead.
    """
    entries = log.get('entries') if isinstance(log.get('entries'), list) else []
    last = entries[-1] if entries and isinstance(entries[-1], dict) else {}
    return 'snapshot:' + sha256_json([capture_id, len(entries), last.get('_requestId'), last.get('startedDateTime')])


def review_reasons(profile):
    """[(kind, message)] why a profile must not be deployed without review. Empty when automatic mode may deploy.

    kind is 'review', or 'unknown-frame' when which frame sent a card request is unknown (a recording in
    progress waits for the finished one; a finished recording needs review).
    """
    profile = profile if isinstance(profile, dict) else {}
    requests = [r for r in profile.get('cardRequests') or [] if isinstance(r, dict)]
    reasons = []
    if profile.get('confidence') == 'low':
        reasons.append(('review', 'The profile\'s confidence is low.'))
    hosts = sorted({str(r.get('host')) for r in requests})
    if len(hosts) != 1:
        reasons.append(('review', f'Card requests go to {len(hosts)} hosts'
                        + (f' ({", ".join(hosts[:5])})' if hosts else '') + '; automatic mode adapts exactly one.'))
    if (profile.get('encryption') or {}).get('suspected'):
        reasons.append(('review', 'Encrypted-looking fields were sent next to the stand-ins.'))
    trackers = sorted({str(r.get('host')) for r in requests if r.get('knownTracker') is True})
    if trackers:
        reasons.append(('review', f'A card request went to a known replay, analytics or error-tracking host '
                                  f'({", ".join(trackers[:5])}).'))
    relations = [frame_relation(r) for r in requests]
    if 'none' in relations:
        reasons.append(('review', 'A card request was sent by a frame unrelated to the card fields.'))
    elif None in relations:
        reasons.append(('unknown-frame', 'Which frame sent a card request is not known.'))
    return reasons


def frame_relation(request):
    """'self' | 'same-origin' | 'ancestor' (acceptable), 'none', or None (unknown).

    Uses the profile's frameCardRelation; a profile without it falls back to frameHasCardFields.
    """
    if 'frameCardRelation' in request:
        value = request['frameCardRelation']
        return value if value in ('self', 'same-origin', 'ancestor', 'none') else None
    flag = request.get('frameHasCardFields')  # A missing key counts as unknown.
    return 'self' if flag is True else 'none' if flag is False else None


def distinct_name(name, tenant):
    """The draft's name plus a short stable suffix, still within the adapter name rule."""
    suffix = sha256_json([tenant, name])[:6]
    return f'{name[:56].rstrip(" ._-") or "adapter"}-{suffix}'


class AdapterWorkflow:
    """Profile a recording, draft an adapter, deploy the draft to Sandbox, or all three at once.

    Shaped like capture_repair.CaptureRepair and shared by the MCP bridge and the Control Panel.
    It never decides whether a surface may write: the MCP bridge requires --adapter-deploy, --auto-adapt
    or --mcp-write, the panel requires --adapter-deploy (or --auto-adapt). Bundles live in
    <captures>/adapters/<capture ID>/, so the panel works with MCP off. Nothing here navigates, reloads,
    submits or retries anything in the browser, and no request is sent to the merchant.
    """
    def __init__(self, registry, environment, captures_directory, *, kit_wrapper=None, fresh_test_card=None):
        self.registry, self.environment = registry, environment
        self.directory = Path(captures_directory)
        self.root = self.directory / 'adapters'
        # The kit's awg script: fresh sessions for wrapper-made sessions go through ./awg session --adapter.
        self.kit_wrapper, self.fresh_test_card = kit_wrapper, fresh_test_card
        self.lock = threading.Lock()
        self.cancelled = threading.Event()

    # ------------------------------------------------------------ public

    def cancel(self):
        """The helper is closing: send no further gateway write and create no session."""
        self.cancelled.set()

    def profile(self, capture_id):
        """{'captureId', 'harSha256', 'sessionId', 'inProgress', 'directory', 'profile'} for a finalized recording."""
        with self.locked(capture_id, wait=BUSY_WAIT):
            return self._profile(capture_id)

    def draft(self, capture_id, name=None):
        """{'captureId', 'harSha256', 'directory', 'bundleFile', 'sourcesDirectory', 'bundle', 'bundleSha256',
        'unfinished', 'edited', 'warnings'}.

        Profiles first if needed. A draft with local edits is returned as it is on disk (`edited`: true), never
        overwritten. `bundleSha256` is what deploy(expected=...) checks; `unfinished` is the deploy gate's list;
        `warnings` lists why automatic mode would not deploy this draft.
        """
        with self.locked(capture_id, wait=BUSY_WAIT):
            return self._draft(capture_id, name)

    def deploy(self, capture_id, enable=False, expected=None, retry_unconfirmed=False):
        """Deploy the saved bundle with its sources as they are now on disk. See deploy() for the result.

        `expected` is the bundleSha256 the developer reviewed; a different draft on disk is refused.
        """
        with self.locked(capture_id, wait=BUSY_WAIT):
            return self._deploy(capture_id, enable, expected, retry_unconfirmed)

    def automatic(self, capture_id, log=None, cancel=None):
        """Profile, draft, deploy with bindings enabled and create a fresh session, with no prompt.

        `log` is an in-memory har['log'] of a recording still in progress; without it the finalized
        recording is read from disk. `cancel` is an optional threading.Event for this call only (the
        panel's Pause): once set, nothing further is written and no session is created, exactly as at
        shutdown. Returns the panel-safe summary described in AUTOMATIC_RESULT.
        """
        if self.environment not in DEPLOYABLE_ENVIRONMENTS:
            raise ValueError('Automatic adaptation is available only in Sandbox.')
        with self.locked(capture_id):
            return self._automatic(capture_id, log, StopSignal(self.cancelled, cancel))

    # ------------------------------------------------------------ plumbing

    @contextmanager
    def locked(self, capture_id, wait=None):
        """The workflow lock. With `wait`, give up after that many seconds instead of blocking a panel request."""
        if not isinstance(capture_id, str) or not CAPTURE_ID.fullmatch(capture_id):
            raise ValueError('Invalid capture ID.')
        if not self.lock.acquire(timeout=-1 if wait is None else wait):
            raise ValueError('Another adaptation is running. Try again when it finishes.')
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.root.chmod(0o700)
            try:
                lock = runtime_lock(self.root)  # Another helper on the same captures folder.
            except ValueError:
                raise ValueError('Another helper is adapting recordings in this folder. Try again when it finishes.') from None
            try:
                yield
            finally:
                lock.close()
        finally:
            self.lock.release()

    def folder(self, capture_id):
        folder = self.root / capture_id
        if folder.is_symlink():
            raise ValueError('The adapter folder must be a local directory.')
        folder.mkdir(mode=0o700, exist_ok=True)
        folder.chmod(0o700)
        return folder

    def catalog(self):
        catalog = self.registry.get(self.environment)
        if not catalog:
            raise ValueError('Connect an account in the panel for this environment first.')
        return catalog

    def ledger(self):
        return Ledger(self.root / 'ledger.json')

    def recording(self, capture_id, log):
        if log is not None:
            if not isinstance(log, dict):
                raise ValueError('The recording snapshot is not a HAR log.')
            return log, snapshot_digest(capture_id, log)
        path = self.directory / (capture_id + '.har')
        if path.is_symlink():
            raise ValueError('Capture must be a local recording.')
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ValueError('Recording not found. Check its capture ID.') from None
        log = json.loads(raw)['log']
        if not (log.get('_capture') or {}).get('stoppedAt'):
            raise ValueError('Stop the recording first: a saved recording must be finished before it is profiled.')
        return log, hashlib.sha256(raw).hexdigest()

    def session(self, log, catalog):
        """The capture's session ID, its saved attributes and its stand-ins grouped by role."""
        context = (log.get('_capture') or {}).get('testContext') or {}
        if context.get('environment') not in (None, self.environment):
            raise ValueError('The recording was made in another environment.')
        sid = context.get('sessionId')
        if not isinstance(sid, str) or not re.fullmatch(r'RS[A-Za-z0-9]+', sid):
            raise ValueError('The recording has no session context. Record with a session selected, '
                             'and type that session\'s stand-ins into the card form.')
        try:
            saved = json.loads(catalog.saved(sid).read_text())
        except FileNotFoundError:
            raise ValueError(f'Session {sid} is not saved on this machine, so its stand-ins are unknown.') from None
        if saved.get('data', {}).get('id') != sid:
            raise ValueError('The saved session does not match the recording.')
        attributes = saved['data'].get('attributes') or {}
        standins = {'card_number': [], 'card_cvc': []}
        # The creation response returns the stand-ins once, in `tokens`; older saved files use `session_aliases`.
        rows = attributes.get('tokens')
        if not isinstance(rows, list) or not rows:
            rows = attributes.get('session_aliases')
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get('format') in standins and isinstance(row.get('value'), str):
                standins[row['format']].append(row['value'])
        return sid, attributes, standins

    # ------------------------------------------------------------ steps

    def _profile(self, capture_id, log=None):
        return self._profile_with_session(capture_id, log)[0]

    def _profile_with_session(self, capture_id, log=None, persist=True):
        """(profile result, saved session attributes, stand-ins by role); the latter two never leave this module.

        With persist=False nothing is written (automatic mode saves a profile only once it shows card traffic,
        so the many recordings follow mode discards leave nothing on disk).
        """
        catalog = self.catalog()
        in_progress = log is not None
        log, digest = self.recording(capture_id, log)
        sid, attributes, standins = self.session(log, catalog)
        import checkout_profile
        profile = checkout_profile.build_profile(log, standins)
        # For a recording in progress harSha256 is a snapshot digest (capture ID, entry count, last entry), not a
        # file hash; digestKind says which. Hashing the whole live log would serialize every body on every check.
        result = {'captureId': capture_id, 'harSha256': digest, 'digestKind': 'snapshot' if in_progress else 'file',
                  'sessionId': sid, 'inProgress': in_progress,
                  'directory': str(self.root / capture_id), 'profile': profile}
        if persist:
            self.save_profile(result)
        return result, attributes, standins

    def save_profile(self, result):
        private_json(self.folder(result['captureId']) / 'profile.json', result)

    def _draft(self, capture_id, name=None, profiled=None):
        if name is not None and (not isinstance(name, str) or not ADAPTER_NAME.fullmatch(name)):
            raise ValueError('Adapter name: 1-63 letters, digits, spaces, dots, dashes or underscores.')
        folder = self.folder(capture_id)
        if profiled is None:
            try:
                profiled = json.loads((folder / 'profile.json').read_text())
            except FileNotFoundError:
                profiled = None
            if not profiled or profiled.get('inProgress'):
                profiled = self._profile(capture_id)
        edited = self.edited(folder)
        if not edited:
            import adapter_draft
            self.save_bundle(folder, adapter_draft.draft(profiled['profile'], name=name), profiled)
        bundle = self.load_bundle(folder)
        return {'captureId': capture_id, 'harSha256': profiled['harSha256'], 'directory': str(folder),
                'bundleFile': str(folder / 'bundle.json'), 'sourcesDirectory': str(folder / 'sources'), 'bundle': bundle,
                'bundleSha256': sha256_json(bundle), 'unfinished': unfinished_text(bundle), 'edited': edited,
                # Why automatic mode would not deploy this draft; the manual paths stay open but show the same reasons.
                'warnings': [text for _, text in review_reasons(profiled['profile'])]}

    def edited(self, folder):
        """True when bundle.json or a source differs from what this tool last drafted there."""
        if not (folder / 'bundle.json').exists():
            return False
        try:
            recorded = json.loads((folder / 'drafted.json').read_text()).get('bundleSha256')
            return recorded != sha256_json(self.load_bundle(folder))
        except (FileNotFoundError, ValueError, AttributeError):
            return True  # A bundle with no record of what was drafted is treated as edited.

    def save_bundle(self, folder, bundle, profiled):
        sources = bundle.get('sources') or {}
        if not isinstance(sources, dict) or any(not isinstance(n, str) or not SOURCE_FILE.fullmatch(n)
                                                or not isinstance(t, str) for n, t in sources.items()):
            raise ValueError('The draft has invalid source files.')
        directory = folder / 'sources'
        for name in sources:
            if (directory / name).is_symlink():
                raise ValueError('Adapter source files must not be symlinks.')
        for name, text in sources.items():
            private_text(directory / name, text)
        stored = {key: item for key, item in bundle.items() if key != 'sources'}
        private_json(folder / 'bundle.json', {**stored, 'sourceFiles': sorted(sources),
                     'captureId': profiled['captureId'], 'harSha256': profiled['harSha256']})
        # What was drafted, so a later draft can tell local edits from its own output.
        private_json(folder / 'drafted.json', {'bundleSha256': sha256_json(self.load_bundle(folder))})

    def load_bundle(self, folder):
        try:
            bundle = json.loads((folder / 'bundle.json').read_text())
        except FileNotFoundError:
            raise ValueError('Draft the adapter first.') from None
        sources = {}
        for name in bundle.pop('sourceFiles', []):
            path = folder / 'sources' / str(name)
            if not isinstance(name, str) or not SOURCE_FILE.fullmatch(name) or path.is_symlink() or not path.is_file():
                raise ValueError('A source file of the draft is missing. Draft the adapter again.')
            sources[name] = path.read_text()  # As edited by the coding agent, not as drafted.
        bundle['sources'] = sources
        for step in bundle.get('operations') or []:
            if isinstance(step, dict) and step.get('step') == 'function' and step.get('file') in sources:
                step['sha256'] = sha256_text(sources[step['file']])
        return bundle

    def run_deploy(self, bundle, enable, retry_unconfirmed=False, cancel=None):
        # A journal of its own, as capture repair keeps: a retry replays instead of writing twice.
        bridge = GatewayBridge(self.registry, self.environment, self.root, allow_writes=True)
        return deploy(bridge.execute, self.catalog(), self.environment, bundle, enable=enable,
                      cancel=cancel if cancel is not None else self.cancelled,
                      ledger=self.ledger(), retry_unconfirmed=retry_unconfirmed)

    def _deploy(self, capture_id, enable, expected=None, retry_unconfirmed=False):
        if self.environment not in DEPLOYABLE_ENVIRONMENTS:
            raise ValueError('Adapter deployment is available only in Sandbox.')
        if enable not in (True, False):
            raise ValueError('enable must be true or false.')
        folder = self.folder(capture_id)
        bundle = self.load_bundle(folder)
        if expected is not None and expected != sha256_json(bundle):
            raise ValueError('The draft changed after it was shown. Review it again before deploying.')
        result = self.run_deploy(bundle, enable, retry_unconfirmed)
        result['captureId'] = capture_id
        private_json(folder / 'deploy.json', result)
        return result

    def adapter_exists(self, adapter_id):
        bridge = GatewayBridge(self.registry, self.environment, self.root)
        try:
            row = bridge.execute({'operation': 'read', 'tenantId': self.catalog().tenant,
                                  'resource': 'agent-gateway-adapters', 'id': adapter_id})
        except Exception:
            return False
        return bool((row.get('data') or {}).get('id'))

    # ------------------------------------------------------------ automatic

    def _automatic(self, capture_id, log, stop=None):
        stop = stop if stop is not None else StopSignal(self.cancelled)
        result = {'captureId': capture_id, 'status': 'failed', 'style': None, 'confidence': None, 'message': '',
                  'adapter': None, 'bindingsEnabled': False, 'session': None, 'unresolved': [],
                  'merchantRequestsSent': 0, 'paymentRetried': False, 'sessionCounts': None, 'cardLikeHosts': []}
        live = log is not None  # A recording still in progress: never decide on partial evidence.
        if stop.is_set():
            return {**result, 'message': stop.message}
        try:
            catalog = self.catalog()
            profiled, attributes, standins = self._profile_with_session(capture_id, log, persist=False)
        except ValueError as error:
            return {**result, 'message': str(error)}
        profile, sid = profiled['profile'], profiled['sessionId']
        style = profile.get('style')
        result.update(style=style, confidence=profile.get('confidence'))
        if style == 'no-card-traffic':
            # Nothing is saved for such a recording; only the hosts go into the result, never a value or body text.
            hosts = card_like_hosts(profile)
            if hosts:
                return {**result, 'status': 'no-card-traffic', 'cardLikeHosts': hosts,
                        'message': f'A card-like number was sent to {", ".join(hosts)}, but it was not this session\'s '
                                   f'stand-in. Type the stand-in card number and security code shown in the Control '
                                   f'Panel for session {sid}, not a real card number, then try the payment again. '
                                   f'Nothing was deployed.'}
            return {**result, 'status': 'no-card-traffic',
                    'message': 'No request carried the session\'s stand-ins yet, so nothing was deployed.'}
        self.save_profile(profiled)  # Card traffic: from here on the evidence is kept with the draft.
        if live and style not in AUTOMATIC_STYLES:
            # Live snapshots carry no frame inventory; the finished recording decides about encryption.
            return {**result, 'status': 'waiting',
                    'message': 'The card may be encrypted in the browser; deciding when the recording is finished.'}
        if live:
            labels = {'card_number': 'Card number', 'card_cvc': 'security code'}
            available = {role for role, values in standins.items() if values}
            seen = {field.get('role') for request in profile.get('cardRequests') or [] if isinstance(request, dict)
                    for field in request.get('fields') or [] if isinstance(field, dict)}
            missing = sorted(available - seen)
            if missing:
                found = sorted(available & seen)
                first = labels[found[0]] if found else 'No card field'
                return {**result, 'status': 'waiting',
                        'message': f"{first[0].upper() + first[1:]} seen; waiting for the {labels[missing[0]].lower()} before adapting."}
        try:
            drafted = self._draft(capture_id, None, profiled)
        except ValueError as error:
            return {**result, 'message': str(error)}
        if drafted['edited']:
            return {**result, 'status': 'needs-review',
                    'message': 'The draft has local edits; automatic mode leaves it alone. Review and deploy it from the '
                               'Control Panel or with adapter_deploy.'}
        bundle, folder = drafted['bundle'], drafted['directory']
        result['unresolved'] = drafted['unfinished']
        if live and result['unresolved']:
            return {**result, 'status': 'waiting',
                    'message': 'Some card requests cannot be mapped yet; deciding when the recording is finished.'}
        if style not in AUTOMATIC_STYLES or result['unresolved']:
            reason = ('The card frame encrypts the card in the browser' if style == 'encrypt-capture'
                      else 'Some card requests could not be mapped to the generic reveal function')
            return {**result, 'status': 'needs-function',
                    'message': f'{reason}, so nothing was deployed. A coding assistant can finish it with the '
                               f'adapter_draft and adapter_deploy tools; the draft is in {folder}.'}
        # A host that receives the plaintext stand-in becomes an allowed host, and default replacement then sends
        # it the real card: deploy without review only when the evidence points at one card frame and one host.
        reasons = review_reasons(profile)
        if live and any(kind == 'unknown-frame' for kind, _ in reasons):
            return {**result, 'status': 'waiting',
                    'message': 'Which frame sent the card is not known yet; deciding when the recording is finished.'}
        if reasons:
            return {**result, 'status': 'needs-review',
                    'message': ' '.join(text for _, text in reasons) + ' Nothing was deployed: review the draft and '
                               'deploy it from the Control Panel or with adapter_deploy.'}

        hosts = sorted((bundle.get('session') or {}).get('allowed_hosts') or [])
        keys = [self.index_key(catalog, hosts, bundle)]
        index_path = self.root / 'index.json'
        try:
            index = json.loads(index_path.read_text())
        except (FileNotFoundError, ValueError):
            index = {}
        # An entry is stored under the drafted bundle's key and, after a rename, under the renamed bundle's key too.
        prior = next((index[k] for k in keys if k in index), None)
        if prior is not None:
            adapter = prior.get('adapter')
            if adapter and not self.adapter_exists(adapter['id']):
                for k in keys:
                    index.pop(k, None)  # The adapter was deleted: deploy again.
                private_json(index_path, index)
                prior = None
        if prior is not None:
            name = (prior.get('adapter') or {}).get('name')
            result.update(adapter=prior.get('adapter'), bindingsEnabled=prior.get('bindingsEnabled', False))
            # Unchanged: the same recording again, a recording made on the session this entry created (its saved
            # file may not echo the adapter), or a session that already runs this adapter with these hosts.
            if not prior.get('sessionPending') and (prior.get('captureId') == capture_id
                                                     or (prior.get('session') or {}).get('id') == sid
                                                     or self.session_has(attributes, name, hosts)):
                return self.with_counts(catalog, {**result, 'status': 'unchanged', 'session': prior.get('session'),
                        'message': 'This checkout was already adapted' + (f"; use session {prior['session']['id']}."
                                   if prior.get('session') else '.')})
            # Deployed earlier: a new recording (or a session that was not created) needs only a fresh session.
            return self._session_step(result, catalog, sid, attributes, hosts, keys, index, index_path, capture_id,
                                      stop, attempted=False)
        # An adapter already in the tenant (any owner) whose enabled bindings cover every card request is used as
        # it is: nothing is deployed. Using it in a new session changes nothing in the tenant, so the ledger is not
        # consulted.
        found = self.existing_adapter(profile)
        if found == 'ambiguous':
            return {**result, 'status': 'needs-review',
                    'message': 'More than one adapter in this tenant already covers this checkout'
                               + self.covering_names(profile) + '. Nothing was deployed: choose one for the session '
                               'in the Control Panel.'}
        if isinstance(found, dict) and found.get('adapterId'):
            existing = {'id': found['adapterId'], 'name': found.get('adapterName') or found['adapterId'], 'existing': True}
            card_hosts = sorted({str(r.get('host')) for r in profile.get('cardRequests') or [] if isinstance(r, dict)
                                 and r.get('host')})
            current = attributes.get('adapter')
            if current in (existing['id'], existing['name']):
                return self.with_counts(catalog, {**result, 'status': 'unchanged', 'adapter': existing,
                        'bindingsEnabled': True, 'session': {'id': sid, 'allowedHosts': attributes.get('allowed_hosts') or []},
                        'message': f"This checkout already has an adapter ({existing['name']}); nothing to do."})
            result.update(adapter=existing, bindingsEnabled=True)
            return self._session_step(result, catalog, sid, attributes, card_hosts, keys, index, index_path, capture_id,
                                      stop, attempted=False, existing=True)
        name = next((op.get('name') for op in bundle.get('operations') or [] if op.get('step') == 'adapter'), None)
        if self.session_has(attributes, name, hosts):
            return self.with_counts(catalog, {**result, 'status': 'unchanged',
                    'session': {'id': sid, 'allowedHosts': attributes.get('allowed_hosts') or []},
                    'message': 'The recording\'s session already runs this adapter with these hosts; nothing was changed.'})

        if stop.is_set():
            return {**result, 'message': stop.message}  # Nothing was attempted: plain failed.
        # Everything is created with bindings disabled first; they are enabled only once every check passed.
        # Any stop after the first gateway call is terminal (deploy-stopped): the recorder must not retry it.
        renamed = False
        enable = False
        while True:
            if enable and stop.is_set():
                return {**result, 'status': 'deploy-stopped', 'message': stop.message + ' Bindings were left disabled.'}
            deployed = self.run_deploy(bundle, enable, cancel=stop)
            deployed['captureId'] = capture_id
            private_json(self.root / capture_id / 'deploy.json', deployed)
            if deployed.get('nameConflict') and not renamed:
                # Another adapter has the drafted name: draft once more under a distinct name and continue.
                renamed = True
                try:
                    drafted = self._draft(capture_id, distinct_name(deployed['nameConflict'], catalog.tenant), profiled)
                except ValueError as error:
                    return {**result, 'status': 'deploy-stopped', 'message': str(error)}
                bundle = drafted['bundle']
                keys.append(self.index_key(catalog, hosts, bundle))
                continue
            if deployed['status'] != 'deployed':
                status = 'unconfirmed' if deployed['status'] == 'unconfirmed' else 'deploy-stopped'
                return {**result, 'status': status, 'bindingsEnabled': deployed.get('bindingsEnabled', False),
                        'message': ('Stopped before enabling anything: ' if not enable else 'Stopped while enabling bindings: ')
                                   + deployed.get('message', 'the deployment did not complete.')}
            if enable or not deployed['bindings']:
                break  # Enabled, or default replacement: destinations only, nothing to enable.
            enable = True
        adapter = deployed.get('adapter')
        result.update(adapter={'id': adapter['id'], 'name': adapter['name']} if adapter else None,
                      bindingsEnabled=deployed.get('bindingsEnabled', False))
        # Recorded before the session step: a repeat on the same evidence retries only the session, never the deploy.
        self.remember(index, index_path, keys, {'captureId': capture_id, 'adapter': result['adapter'], 'session': None,
                                                'bindingsEnabled': result['bindingsEnabled'], 'sessionPending': True})
        return self._session_step(result, catalog, sid, attributes, hosts, keys, index, index_path, capture_id, stop)

    @staticmethod
    def index_key(catalog, hosts, bundle):
        return sha256_json([catalog.tenant, hosts, sha256_json({'operations': bundle.get('operations'),
                                                                 'sources': bundle.get('sources')})])

    @staticmethod
    def remember(index, index_path, keys, entry):
        for key in keys:
            index[key] = dict(entry)
        private_json(index_path, index)

    def _session_step(self, result, catalog, sid, attributes, hosts, keys, index, index_path, capture_id,
                      stop=None, attempted=True, existing=False):
        """Create the fresh session for a deployed (or `existing`) adapter; record it in the index once created.

        `attempted` is False when this call wrote nothing (an earlier call deployed, or the adapter already
        existed): a stop is then plain failed.
        """
        stop = stop if stop is not None else StopSignal(self.cancelled)
        if stop.is_set():
            return {**result, 'status': 'deploy-stopped' if attempted else 'failed',
                    'message': stop.message + ' No session was created.'}
        adapter = result['adapter']
        what = (f"the existing adapter {adapter['name']} (nothing was deployed)" if existing else
                f"adapter {adapter['name']} with its bindings enabled" if adapter else 'the card hosts')
        merged = sorted(set(attributes.get('allowed_hosts') or []) | set(hosts))
        state = 'already exists in this tenant' if existing else 'deployed'
        left = (f"Adapter {adapter['name']} ({adapter['id']}) {state}; create a session with adapter {adapter['id']} "
                if adapter else 'Card hosts deployed; create a session ') + f"and hosts {', '.join(merged)}."
        no_session = {**result, 'status': 'deployed-no-session', 'session': {'id': None, 'allowedHosts': merged},
                      'message': left}
        try:
            import adapter_session
        except ImportError:
            return no_session
        options = {'adapter': adapter['id'] if adapter else '', 'allowed_hosts': hosts, 'kit_wrapper': self.kit_wrapper}
        storer = self.fresh_test_card
        if storer is None and self.environment != 'live':
            # Panel-made sessions are reproduced with the public test card (stored only outside Live), so
            # they get a fresh session too; fresh_session uses it only when the old session held that card.
            factory = getattr(adapter_session, 'public_test_card_storer', None)
            try:
                storer = factory(catalog) if factory else None
            except ValueError:
                storer = None
        if storer is not None:
            options['fresh_test_card'] = storer
        created = adapter_session.fresh_session(catalog, sid, **options)
        if created.get('status') == 'unknown':
            # A repeat with the same arguments only waits on the same creation job; it never creates a second session.
            return {**result, 'status': 'unconfirmed', 'session': {'id': None, 'allowedHosts': merged},
                    'message': left[:-1] + '. VGS has not confirmed the new session yet; refresh the session list '
                               'before creating one.'}
        if created.get('status') != 'created':
            return no_session
        sid_new = created.get('sessionId')
        result.update(status='adapted', session={'id': sid_new, 'allowedHosts': created.get('allowedHosts') or merged},
                      message=f"{'Used' if existing else 'Deployed'} {what} and created session {sid_new}. It lasts only a few minutes (your vault's "
                              'session lifetime, 5 minutes by default): select it in the Control Panel if it is listed '
                              'as available, then promptly reload the checkout through it and enter the card again. '
                              'Nothing was submitted.')
        self.remember(index, index_path, keys, {'captureId': capture_id, 'adapter': result['adapter'],
                                                'session': result['session'], 'bindingsEnabled': result['bindingsEnabled']})
        return result

    def existing_adapter(self, profile):
        """adapter_match.existing_adapter on the tenant's bindings and adapters (read-only): a dict, 'ambiguous'
        or None. Without adapter_match, or when the tenant cannot be read, None: the usual draft-and-deploy path."""
        self._covering = []
        try:
            import adapter_match
        except ImportError:
            return None
        requests = [r for r in profile.get('cardRequests') or [] if isinstance(r, dict)]
        if not requests:
            return None
        try:
            reader = Deployment(GatewayBridge(self.registry, self.environment, self.root).execute, self.catalog().tenant,
                                self.environment, {}, False)
            bindings, adapters = reader.read_all(BINDINGS), reader.read_all('agent-gateway-adapters')
            found = adapter_match.existing_adapter(requests, bindings, adapters)
        except Exception:
            return None
        hosts = {str(r.get('host') or '').lower() for r in requests}
        names = {reference_id(a.get('id')): (a.get('attributes') or {}).get('name') for a in adapters if isinstance(a, dict)}
        self._covering = sorted({str(names.get(reference_id((b.get('attributes') or {}).get('adapter'))) or
                                     reference_id((b.get('attributes') or {}).get('adapter')))
                                 for b in bindings if isinstance(b, dict)
                                 and (b.get('attributes') or {}).get('enabled') is True
                                 and normal_when((b.get('attributes') or {}).get('when'))['host'] in hosts})
        return found if found == 'ambiguous' or isinstance(found, dict) else None

    def covering_names(self, profile):
        names = [name for name in getattr(self, '_covering', []) if name and name != 'None']
        return f" ({', '.join(names[:5])})" if names else ''

    def with_counts(self, catalog, result):
        """Add what VGS reports for the session the result points at (read-only; never fails the result)."""
        target = (result.get('session') or {}).get('id')
        if not isinstance(target, str) or not re.fullmatch(r'RS[A-Za-z0-9]+', target):
            return result
        try:
            attributes = catalog.client.api('GET', '/reveal-sessions/' + target)['data']['attributes']
            reveals, refusals = attributes.get('reveal_count'), attributes.get('refusal_count')
        except Exception:
            return result
        if not isinstance(reveals, int):
            return result
        counts = {'reveals': reveals, 'refusals': refusals if isinstance(refusals, int) else None}
        note = (f' VGS revealed the card on {reveals} request(s) in this session.' if reveals else
                ' VGS has not revealed the card in this session yet; new bindings can take up to two minutes to reach '
                'the proxy.')
        return {**result, 'sessionCounts': counts, 'message': result['message'] + note}

    def session_has(self, attributes, name, hosts):
        """True when the recording's session already runs this adapter (by name or ID) with these hosts."""
        allowed = set(attributes.get('allowed_hosts') or [])
        if not set(hosts) <= allowed:
            return False
        current = attributes.get('adapter')
        if not name:
            return True  # Default replacement: the hosts are all it needs.
        if not isinstance(current, str) or not current:
            return False
        if current == name:
            return True
        if not re.fullmatch(r'AD[A-Za-z0-9]+', current):
            return False
        bridge = GatewayBridge(self.registry, self.environment, self.root)
        try:
            row = bridge.execute({'operation': 'read', 'tenantId': self.catalog().tenant,
                                  'resource': 'agent-gateway-adapters', 'id': current})
        except Exception:
            return False
        return (row.get('data') or {}).get('attributes', {}).get('name') == name


# AdapterWorkflow.automatic returns these keys. status is one of AUTOMATIC_STATUSES; only 'waiting' is
# non-terminal (a recording in progress whose evidence is incomplete: the next snapshot decides again).
AUTOMATIC_RESULT = ('captureId', 'status', 'style', 'confidence', 'message', 'adapter', 'bindingsEnabled', 'session',
                    'unresolved', 'merchantRequestsSent', 'paymentRetried', 'sessionCounts', 'cardLikeHosts')
CARD_LIKE_HOSTS_MAX = 5


def card_like_hosts(profile):
    """The distinct hosts (sorted, at most 5) that received a card-like number other than the session's stand-ins,
    from the profile's cardLikeWithoutStandin entries. A profile without the key (an older checkout_profile) gives []."""
    entries = profile.get('cardLikeWithoutStandin') if isinstance(profile, dict) else None
    if not isinstance(entries, list):
        return []
    hosts = {entry['host'].strip().lower() for entry in entries
             if isinstance(entry, dict) and isinstance(entry.get('host'), str)
             and re.fullmatch(r'[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?', entry['host'].strip())}
    return sorted(hosts)[:CARD_LIKE_HOSTS_MAX]
# 'failed' is only for problems before any gateway call (the recorder may try again on new evidence);
# 'deploy-stopped' is any stop after a deployment began, and 'needs-review' leaves the decision to a person.
AUTOMATIC_STATUSES = ('adapted', 'deployed-no-session', 'waiting', 'needs-function', 'needs-review', 'no-card-traffic',
                      'unchanged', 'deploy-stopped', 'unconfirmed', 'failed')
