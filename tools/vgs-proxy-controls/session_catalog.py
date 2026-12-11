"""Environment-scoped session companion. Account credentials remain in this local process."""
import argparse
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import Request

from awg_dev_api import API, KIT, TENANT, Client
from session_operations import Operations, private_json
from account_files import AccountFileError, discover_tenants
from saved_accounts import saved_accounts
from credential_picker import CredentialFilePicker
from panel_recording import TestRecording, RecordingError
from egress_profiles import EgressProfiles, EgressProfileError
from environments import ENVIRONMENTS, EnvironmentClient, domains, matches_session_proxy, matches_session_pac
from gateway_view import GatewayViewError, read_configuration
from session_certificates import CertificateError, session_certificate, SessionDetailsError, session_details, ca_trusted_locally


def alive(attrs):
    return attrs.get('state', 'active') == 'active' and datetime.fromisoformat(attrs['expires_at'].replace('Z', '+00:00')) > datetime.now(timezone.utc)


def session_config(path, ca_bundle, environment="dev", tenant=TENANT):
    endpoints = domains(environment, tenant)
    document = json.loads(path.read_text())
    sid, a = document['data']['id'], document['data']['attributes']
    if not re.fullmatch(r'RS[A-Za-z0-9]+', sid):
        raise ValueError('Invalid session ID')
    pac = urlsplit(a['proxy']['pac_url'])
    vgs = urlsplit(a['proxy']['url'])
    if (not matches_session_pac(a['proxy']['pac_url'], sid, environment)
            or not matches_session_proxy(a['proxy']['url'], environment, tenant)
            or not vgs.username or not vgs.password):
        raise ValueError('Session does not match this environment and tenant')
    if a['proxy']['ca_bundle'].strip() != ca_bundle.strip() and not ca_trusted_locally(a['proxy']['ca_bundle']):
        raise ValueError('Different session CA: trust it locally or relaunch with this CA')
    credentials = {f'{vgs.hostname}:{vgs.port}': {'username': unquote(vgs.username), 'password': unquote(vgs.password)}}
    proxies = {'session': {'scheme': vgs.scheme, 'host': vgs.hostname, 'port': vgs.port}, 'egress': None}
    egress = a.get('egress_proxy_settings') or {}
    if egress.get('type') == 'custom':
        if egress.get('scheme') not in ('http', 'https') or not egress.get('hostname') or not isinstance(egress.get('port'), int):
            raise ValueError('Unsupported egress endpoint')
        proxies['egress'] = {'scheme': egress['scheme'], 'host': egress['hostname'], 'port': egress['port']}
        if egress.get('has_password') or egress.get('username'):
            candidates = []
            request = path.with_suffix('.request.json')
            if request.is_file():
                candidates.append(json.loads(request.read_text())['data']['attributes'].get('egress_proxy_settings') or {})
            saved = next((c for c in candidates if all(c.get(k) == egress.get(k) for k in ('scheme', 'hostname', 'port', 'username'))
                          and isinstance(c.get('password'), str) and c['password'] and c['password'] != '********'), None)
            if saved is None:
                raise ValueError('Missing saved egress credentials')
            credentials[f"{egress['hostname']}:{egress['port']}"] = {'username': saved['username'], 'password': saved['password']}
    return {'sessionId': sid, 'environment': environment, 'tenantId': tenant, 'expiresAt': a['expires_at'], 'pacUrl': a['proxy']['pac_url'],
            'pacSource': urlunsplit((pac.scheme, pac.netloc, pac.path, '', '')),
            'proxies': proxies, 'credentials': credentials}


class Catalog:
    def __init__(self, session_path, client=None, sessions_directory=None, *, ca_bundle=None, use_settings=True, **operation_options):
        self.path = Path(session_path) if session_path else None
        self.sessions_directory = Path(sessions_directory or KIT / ".state-dev/sessions")
        self.initial = json.loads(self.path.read_text()) if self.path else None
        self.ca = ca_bundle if ca_bundle is not None else self.initial['data']['attributes']['proxy']['ca_bundle']
        self.client = client or Client()
        self.environment = getattr(self.client, "environment", "dev")
        self.tenant = getattr(self.client, "tenant", TENANT)
        self.lock = threading.Lock()
        settings = KIT / '.proxy-controls.json'
        configured = json.loads(settings.read_text()) if use_settings and settings.exists() else {}
        configured = {k: v for k, v in configured.items() if k in ('egress_file', 'tokenizer_socket', 'capture_profile', 'slot_file')}
        configured.update({k: v for k, v in operation_options.items() if v is not None})
        self.operations = Operations(self.client, self.sessions_directory, **configured)

    def saved(self, sid):
        if self.initial and self.initial['data']['id'] == sid:
            return self.path
        return self.sessions_directory / (sid + '.json')

    def listing(self):
        rows, offset = [], 0
        while True:
            result = self.client.api('GET', f'/reveal-sessions?state=active&limit=100&offset={offset}')
            data = result['data']
            for item in data:
                a, sid = item['attributes'], item['id']
                reason = None
                try:
                    if not alive(a):
                        raise ValueError('Expired or revoked')
                    session_config(self.saved(sid), self.ca, self.environment, self.tenant)
                except FileNotFoundError:
                    reason = 'Proxy credentials not saved on this computer'
                except ValueError as e:
                    reason = str(e) if str(e) in ('Different session CA: trust it locally or relaunch with this CA', 'Missing saved egress credentials', 'Expired or revoked') else 'Saved session configuration unavailable'
                except (KeyError, TypeError):
                    reason = 'Saved session configuration unavailable'
                rows.append({'sessionId': sid, 'expiresAt': a.get('expires_at'), 'available': reason is None,
                             'reason': reason, 'hosts': a.get('allowed_hosts', [])})
            offset += len(data)
            if not data or offset >= result.get('meta', {}).get('total_elements', offset):
                break
            if offset >= 10000:
                raise ValueError('Session list limit exceeded')
        return {'sessions': rows, 'checkedAt': datetime.now(timezone.utc).isoformat()}

    def configuration(self, sid):
        a = self.client.api('GET', '/reveal-sessions/' + sid)['data']['attributes']
        if not alive(a):
            raise ValueError('Session expired or revoked')
        config = session_config(self.saved(sid), self.ca, self.environment, self.tenant)
        config['expiresAt'] = a['expires_at']
        return config

    def pac(self, sid):
        config = session_config(self.saved(sid), self.ca, self.environment, self.tenant)
        with self.client.opener.open(Request(config['pacUrl']), timeout=15) as response:
            body = response.read(65537).decode('utf-8')
        if len(body.encode()) > 65536 or 'FindProxyForURL' not in body:
            raise ValueError('Invalid PAC response')
        # PAC scripts have routes, not proxy secrets. Do not return an error body.
        for credentials in config['credentials'].values():
            for value in credentials.values():
                if value and value in body:
                    raise ValueError('PAC contains authentication data')
        return {'pacScript': body, 'fetchedAt': datetime.now(timezone.utc).isoformat()}


class CatalogRegistry:
    def __init__(self, initial, profiles=None):
        self.initial = initial
        self.profile_file = Path(initial.sessions_directory).parent / ".proxy-controls-accounts.json" if hasattr(initial, "sessions_directory") else None
        self.egress_profiles = EgressProfiles(Path(initial.sessions_directory).parent / ".proxy-controls-egress.json") if hasattr(initial, "sessions_directory") else None
        self.saved_profiles = {}
        self.default = getattr(initial, 'environment', 'dev')
        self.catalogs = {self.default: initial}
        self.profiles = profiles or {}
        self.lock = threading.Lock()
        directories = {str(Path(initial.sessions_directory).resolve())} if hasattr(initial, 'sessions_directory') else set()
        for environment, profile in self.profiles.items():
            if environment not in ENVIRONMENTS or environment == self.default:
                raise ValueError('Profiles must describe other environments')
            if set(profile) - {'credentials_file', 'sessions_directory', 'tokenizer_socket', 'egress_file'}:
                raise ValueError('Unknown profile fields')
            directory = str(Path(profile['sessions_directory']).resolve())
            if directory in directories: raise ValueError('Environments require separate session directories')
            directories.add(directory)

        if self.profile_file and self.profile_file.exists():
            stored = json.loads(self.profile_file.read_text())
            for environment, profile in stored.items():
                if environment not in ENVIRONMENTS or not isinstance(profile, dict) or set(profile) - {'credentials_file','tenant_id','sessions_directory','tokenizer_socket','egress_file'}:
                    raise ValueError('Invalid saved account profile')
            self.saved_profiles = stored
            self.profiles = {**self.profiles, **stored}
            for environment in stored: self.catalogs.pop(environment, None)

    def get(self, environment):
        if environment not in ENVIRONMENTS: raise ValueError('Unknown environment')
        with self.lock:
            if environment not in self.catalogs and environment in self.profiles:
                profile = self.profiles[environment]
                initial = self.initial
                self.catalogs[environment] = Catalog(None, EnvironmentClient(profile['credentials_file'], environment, profile.get('tenant_id')),
                    profile['sessions_directory'], ca_bundle=initial.ca, use_settings=False,
                    egress_file=profile.get('egress_file'), tokenizer_socket=profile.get('tokenizer_socket'),
                    capture_profile=initial.operations.capture_profile, slot_file=initial.operations.slot_file)
            catalog = self.catalogs.get(environment)
            if catalog: catalog.operations.egress_profiles = self.egress_profiles
            return catalog

    def account(self, environment):
        saved = saved_accounts(environment)
        try:
            catalog = self.get(environment)
        except (OSError, ValueError, KeyError):
            catalog = None
        if catalog:
            result = catalog.operations.account()
            return {'configured': True, 'environment': environment, 'domains': domains(environment, result.get('tenantId')), 'credentialsFile': getattr(getattr(catalog, 'client', None), 'credentials_file', None), **result, **saved}
        return {'environment': environment, 'tenantId': None, 'configured': False, 'connected': False,
                'domains': domains(environment), 'scopes': [], 'creationAvailable': False, 'tokenizerReady': False, **saved}

    def connect(self, environment, options):
        if environment not in ENVIRONMENTS or not isinstance(options, dict) or set(options) - {'credentialsFile', 'tenantId'}:
            raise AccountFileError('Choose an environment and a local credentials file.')
        client = EnvironmentClient(options.get('credentialsFile'), environment, allow_unresolved=True)
        choices = discover_tenants(client)
        selected = options.get('tenantId')
        if selected:
            if selected not in [row['tenantId'] for row in choices]:
                raise AccountFileError('Choose a tenant returned for this service account.')
        elif len(choices) == 1:
            selected = choices[0]['tenantId']
        else:
            return {'selectionRequired':True, 'tenants':choices}
        client.tenant = client.env['VGS_TENANT'] = selected
        with self.lock:
            old = self.catalogs.get(environment)
            if old and any(job.get('status') == 'running' for job in old.operations.jobs.values()):
                raise AccountFileError('Wait for the current session or card operation to finish.')
            if old and old.tenant == client.tenant:
                directory, session_path = old.sessions_directory, old.path
                egress_file, tokenizer_socket = old.operations.egress_file, old.operations.tokenizer_socket
            else:
                if not self.profile_file: raise AccountFileError('The helper needs a local sessions directory before connecting an account.')
                directory = self.profile_file.parent / 'control-panel-sessions' / environment / client.tenant
                session_path, egress_file, tokenizer_socket = None, None, None
            candidate = Catalog(session_path, client, directory, ca_bundle=self.initial.ca, use_settings=False,
                egress_file=egress_file, tokenizer_socket=tokenizer_socket,
                capture_profile=self.initial.operations.capture_profile, slot_file=self.initial.operations.slot_file)
            account = candidate.operations.account()
            if not account.get('connected'):
                raise AccountFileError('Authentication failed. Check the file and selected environment.')
            try:
                client.api('GET', '/reveal-sessions?state=active&limit=1')
            except Exception:
                raise AccountFileError('This account cannot read sessions for that tenant. Check the tenant ID and reveal-sessions:read permission.') from None
            profile = {'credentials_file':client.credentials_file, 'tenant_id':client.tenant, 'sessions_directory':str(directory),
                       **({'egress_file':str(egress_file)} if egress_file else {}),
                       **({'tokenizer_socket':str(tokenizer_socket)} if tokenizer_socket else {})}
            saved = {**self.saved_profiles, environment:profile}
            if self.profile_file: private_json(self.profile_file, saved)
            self.saved_profiles, self.profiles = saved, {**self.profiles, environment:profile}
            self.catalogs[environment] = candidate
        return self.account(environment)


class AdaptError(ValueError):
    """A refusal or failure of the panel's adapt routes; the message is safe to show."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


ADAPT_DEPLOY_OFF = ('Deployment from the panel is off: the kit was started with --no-adapt. Start it with ./awg start '
                    '(or ./awg start --review to deploy only from this button).')
ADAPT_TEXT = 300
ADAPT_JOBS = 50  # Deploy jobs kept for status reads.


def _text(value, limit=ADAPT_TEXT):
    return value[:limit] if isinstance(value, str) else None


def adapt_summary(result, environment, deploy_flag, relaunch=False):
    """Panel view of a profile and draft: no function source, bodies, inputs or stand-ins."""
    profile = (result.get('profile') or {}).get('profile') or {}
    bundle = (result.get('draft') or {}).get('bundle') or {}
    operations = [o for o in bundle.get('operations') or [] if isinstance(o, dict)]
    frames = [f for f in profile.get('frames') or [] if isinstance(f, dict)]
    requests = [r for r in profile.get('cardRequests') or [] if isinstance(r, dict)]
    drafted = result.get('draft') or {}
    # The deploy gate: the workflow's `unfinished` list when it reports one (the same check deploy() makes),
    # else the draft's own unresolved items.
    gate = drafted['unfinished'] if isinstance(drafted.get('unfinished'), list) else bundle.get('unresolved') or []
    unresolved = [_text(u.get('what') if isinstance(u, dict) else u) for u in gate]
    unresolved = [u for u in unresolved if u]
    adapter = next((o.get('name') for o in operations if o.get('step') == 'adapter'), None)
    style = profile.get('style')
    digest = drafted.get('bundleSha256')
    reasons = []
    if not deploy_flag: reasons.append(ADAPT_DEPLOY_OFF)
    if environment not in ('sandbox', 'dev'): reasons.append('Adapters are deployed only to Sandbox from this panel.')
    if unresolved: reasons.append('The draft has unresolved items; finish them with the assistant before deploying.')
    if style == 'no-card-traffic' or not operations: reasons.append('There is nothing to deploy for this recording.')
    return {
        'captureId': result.get('captureId'), 'environment': environment,
        'style': style, 'confidence': profile.get('confidence'),
        'provider': _text((profile.get('provider') or {}).get('name'), 80),
        'pageHost': _text((profile.get('page') or {}).get('host'), 253),
        'cardFrames': [{'origin': _text(f.get('origin'), 300), 'crossOrigin': bool(f.get('crossOrigin')),
                        'roles': sorted({c.get('role') for c in f.get('cardFields') or [] if isinstance(c, dict) and c.get('role')})}
                       for f in frames][:20],
        'cardRequests': [{'host': _text(r.get('host'), 253), 'method': _text(r.get('method'), 10),
                          'pathPattern': _text(r.get('pathPattern'), 300), 'status': r.get('status') if isinstance(r.get('status'), int) else None,
                          'refusal': _text(r.get('refusal'), 40),
                          'fields': [{'role': f.get('role'), 'location': f.get('location'), 'path': _text(f.get('path'), 200),
                                      'form': f.get('form')} for f in r.get('fields') or [] if isinstance(f, dict)][:20]}
                         for r in requests][:20],
        'plan': {
            'destinations': [_text(o.get('host'), 253) for o in operations if o.get('step') == 'destination'][:50],
            'functions': [{'file': _text(o.get('file'), 120), 'sha256': _text(o.get('sha256'), 64),
                           'extensionPoint': _text(o.get('extension_point'), 40)} for o in operations if o.get('step') == 'function'][:20],
            'adapter': _text(adapter, 80),
            'bindings': [{'key': _text(o.get('key'), 120), 'when': {k: _text(v, 300) for k, v in (o.get('when') or {}).items()
                                                                     if k in ('host', 'method', 'path')}}
                         for o in operations if o.get('step') == 'binding'][:100]},
        'session': {'adapter': _text(adapter, 80),
                    'allowedHosts': [_text(h, 253) for h in (bundle.get('session') or {}).get('allowed_hosts') or []][:20]},
        'unresolved': unresolved[:20],
        'notes': [n for n in (_text(n, 400) for n in bundle.get('notes') or []) if n][:20],
        'limits': [n for n in (_text(n, 400) for n in profile.get('limits') or []) if n][:20],
        'evidence': [n for n in (_text(n, 400) for n in profile.get('evidence') or []) if n][:20],
        'warnings': [n for n in (_text(n, 400) for n in drafted.get('warnings') or []) if n][:20],
        # The digest of the draft as it would be deployed; the deploy request sends it back as `expected`.
        'bundleSha256': digest if isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest) else None,
        'edited': drafted.get('edited') is True,
        'deployEnabled': not reasons, 'deployReason': reasons[0] if reasons else None,
        # Cloud browser: the session cannot be switched here; the launcher restarts the browser on a new one.
        'relaunch': bool(relaunch),
    }


def deploy_summary(result):
    """Panel view of a deployment: identifiers, readback and the next step only."""
    result = result if isinstance(result, dict) else {}
    keep = {key: result[key] for key in ('status', 'message', 'adapter', 'created', 'reused', 'readback', 'session',
                                         'bindingsEnabled', 'unresolved', 'notes') if key in result}
    # Rollback steps keep only where to act: the prior attributes of a binding carry its function inputs.
    if isinstance(result.get('rollback'), list):
        keep['rollback'] = [{key: row[key] for key in ('method', 'path', 'note') if key in row}
                            for row in result['rollback'] if isinstance(row, dict)]
    return json.loads(json.dumps(keep, default=str))


class CatalogServer:
    def __init__(self, session_path, catalog=None, profiles=None, file_picker=None, recording=None,
                 recording_browser_url=None, captures_directory=None, repair_policy=None,
                 adapter_deploy=False, auto_adapt=False, auto_record_url=None, adapt_workflow=None, auto_follow=False,
                 recording_connect_file=None, adapt_relaunch=False, card_autofill=True):
        initial = catalog or Catalog(session_path)
        if profiles is None:
            settings = KIT / ".proxy-controls.json"
            profiles = json.loads(settings.read_text()).get("environments", {}) if settings.exists() else {}
        self.registry = registry = CatalogRegistry(initial, profiles)
        self.mcp_status = {'enabled': False}
        owner = self
        self.file_picker = picker = file_picker or CredentialFilePicker()
        token = secrets.token_urlsafe(32)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.handle_request(False)

            def do_POST(self):
                self.handle_request(True)

            def handle_request(self, write):
                if (self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}'
                        or not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + token)
                        or (self.headers.get('Origin') and not re.fullmatch(r'chrome-extension://[a-p]{32}', self.headers['Origin']))):
                    self.send_error(403)
                    return
                try:
                    route, environment = self.path, registry.default
                    if route.startswith('/environments/'):
                        match = re.fullmatch(r'/environments/(dev|sandbox|live)(/.*)', route)
                        if not match: raise ValueError('Unknown environment')
                        environment, route = match.groups()
                    catalog = registry.get(environment) if route not in ('/account', '/credentials', '/egress-profiles') and not route.startswith(('/credentials/', '/recording')) else None
                    if route == '/gateway/read' and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 4096 or self.headers.get('Content-Type') != 'application/json':
                            raise GatewayViewError('Invalid gateway selection.')
                        data = read_configuration(registry, environment, json.loads(self.rfile.read(length)))
                    elif route in ('/recording/adapt', '/recording/adapt/deploy') and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 4096 or self.headers.get('Content-Type') != 'application/json':
                            raise AdaptError('Invalid adapt request.')
                        options = json.loads(self.rfile.read(length))
                        data = (owner.adapt_deploy if route.endswith('/deploy') else owner.adapt_recording)(environment, options)
                    elif not write and (match := re.fullmatch(r'/recording/adapt/deploy/([a-f0-9-]{36})', route)):
                        data = owner.adapt_status(environment, match[1])
                    elif route in ('/recording/follow', '/recording/follow/pause') and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 1024 or self.headers.get('Content-Type') != 'application/json':
                            raise RecordingError('Invalid follow request.')
                        options = json.loads(self.rfile.read(length))
                        if not isinstance(options, dict):
                            raise RecordingError('Invalid follow request.')
                        if route.endswith('/pause'):
                            if set(options) != {'paused'}: raise RecordingError('Invalid pause request.')
                            data = owner.recording.pause(options['paused'])
                        else:
                            if set(options) - {'sessionId'}: raise RecordingError('Invalid follow request.')
                            sid = options.get('sessionId')
                            data = owner.recording.follow({'sessionId': sid, 'environment': environment,
                                                           'card': owner.card_session(environment, sid)})
                    elif route == '/recording' and not write:
                        data = owner.recording.status()
                    elif route == '/recording/tabs' and not write:
                        data = {'tabs': owner.recording.tabs()}
                    elif route in ('/recording/start', '/recording/stop') and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 12288 or self.headers.get('Content-Type') != 'application/json':
                            raise RecordingError('Invalid recording request.')
                        options = json.loads(self.rfile.read(length))
                        if route.endswith('/stop'):
                            if options != {}: raise RecordingError('Invalid stop request.')
                            data = owner.recording.stop()
                        else:
                            data = owner.recording.start({**options, 'environment': environment})
                    elif route == '/egress-profiles':
                        if write:
                            length = int(self.headers.get('Content-Length', '0'))
                            if not 0 < length <= 8192 or self.headers.get('Content-Type') != 'application/json':
                                raise EgressProfileError('Enter a name and proxy settings.')
                            data = registry.egress_profiles.save(json.loads(self.rfile.read(length)))
                        else:
                            data = registry.egress_profiles.listing()
                    elif route == '/account' and not write:
                        data = {**registry.account(environment), 'mcp': owner.mcp_status}
                    elif route == '/credentials/files' and not write:
                        data = saved_accounts(environment)
                    elif route == '/credentials' and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 8192 or self.headers.get('Content-Type') != 'application/json':
                            raise AccountFileError('Choose a local credentials file.')
                        data = registry.connect(environment, json.loads(self.rfile.read(length)))
                    elif route == '/credentials/picker' and write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 32 or self.headers.get('Content-Type') != 'application/json' or json.loads(self.rfile.read(length)) != {}:
                            raise AccountFileError('Choose the file with the Browse button.')
                        data = picker.start(environment)
                    elif not write and (match := re.fullmatch(r'/credentials/picker/([a-f0-9-]{36})', route)):
                        data = picker.status(environment, match[1])
                    elif not catalog:
                        raise ValueError('Configure this environment in the local helper first')
                    elif write:
                        length = int(self.headers.get('Content-Length', '0'))
                        if route not in ('/sessions', '/cards', '/collect-token', '/saved-cards') or not 0 < length <= 24576 or self.headers.get('Content-Type') != 'application/json':
                            self.send_error(400)
                            return
                        value = json.loads(self.rfile.read(length))
                        if route == '/collect-token': data = catalog.operations.collect_token(value)
                        elif route == '/saved-cards': data = catalog.operations.save_card(value)
                        else: data = catalog.operations.create_card(value) if route == '/cards' else catalog.operations.create(value)
                    elif route == '/adapters':
                        data = catalog.operations.adapters()
                    elif route == '/saved-cards':
                        data = catalog.operations.saved_cards()
                    elif match := re.fullmatch(r'/sessions/(RS[A-Za-z0-9]+)/details', route):
                        data = session_details(catalog, match[1])
                    elif match := re.fullmatch(r'/sessions/(RS[A-Za-z0-9]+)/ca', route):
                        data = session_certificate(catalog, match[1])
                    elif match := re.fullmatch(r'/operations/([a-f0-9-]{36})', route):
                        data = catalog.operations.status(match[1])
                    else:
                        with catalog.lock:
                            if route == '/sessions':
                                data = catalog.listing()
                            elif match := re.fullmatch(r'/sessions/(RS[A-Za-z0-9]+)/(config|pac)', route):
                                data = catalog.configuration(match[1]) if match[2] == 'config' else catalog.pac(match[1])
                            else:
                                self.send_error(404)
                                return
                    status = 200
                except SessionDetailsError as error:
                    status, data = 400, {'sessionDetailsError': str(error)}
                except CertificateError as error:
                    status, data = 400, {'certificateError': str(error)}
                except GatewayViewError as error:
                    status, data = 400, {'gatewayError': str(error)}
                except AdaptError as error:
                    status, data = error.status, {'adaptError': str(error)}
                except RecordingError as error:
                    status, data = 400, {'recordingError': str(error)}
                except EgressProfileError as error:
                    status, data = 400, {'egressError': str(error)}
                except AccountFileError as error:
                    status, data = 400, {'accountError': str(error)}
                except ValueError:
                    status, data = 400, {'error': 'Invalid session input. Check aliases, hostnames and local configuration.'}
                except Exception:
                    status, data = 503, {'error': 'Session data unavailable. Refresh or check the local session files.'}
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        from capture_repair import CaptureRepair
        captures_directory = captures_directory or Path(getattr(initial, 'sessions_directory', KIT / '.state-dev/sessions')).parent / 'test-captures'
        self.repair = CaptureRepair(registry, captures_directory, repair_policy)
        # Adapter drafting for the Recording view. The workflow never decides whether this surface may write:
        # deployment needs --adapter-deploy, and automatic adaptation needs --auto-adapt.
        self.adapter_deploy, self.auto_adapt = bool(adapter_deploy), bool(auto_adapt)
        self.auto_follow = self.auto_adapt and bool(auto_follow)  # Follow mode needs automatic adaptation.
        # Cloud browser (Kernel, Browserbase): the launcher restarts it on the fresh session after an adaptation.
        self.adapt_relaunch, self.relaunch_announced = bool(adapt_relaunch), set()
        self.adapt_workflows, self.adapt_jobs, self.adapt_lock = {}, {}, threading.Lock()
        if adapt_workflow is None:
            def adapt_workflow(environment):
                from adapter_deploy import AdapterWorkflow
                return AdapterWorkflow(registry, environment, captures_directory)
        self.adapt_factory = adapt_workflow
        try:
            self.adapt = self.workflow(registry.default)
        except Exception:
            self.adapt = None  # The helper still starts; the adapt routes report that drafting is unavailable.
        self.recording = recording or TestRecording(recording_browser_url,
            captures_directory, profile=getattr(initial.operations, 'capture_profile', None),
            repair=self.repair.automatic if repair_policy else None,
            adapt=self.automatic_adapt if auto_adapt else None, adapt_cancel=self.cancel_adapt if auto_adapt else None,
            auto_start=auto_record_url, auto_follow=self.auto_follow, connect_file=recording_connect_file,
            relaunch=self.adapt_relaunch, on_terminal=self.announce_adapted if self.adapt_relaunch else None,
            # The private helper log: one line per change of the recorder's state or automatic result.
            log=self.recorder_log if auto_adapt else None)
        self.server.daemon_threads = True
        self.config = {'url': f'http://127.0.0.1:{self.server.server_port}', 'token': token, 'environments': True, 'environment': registry.default}
        if self.auto_adapt:
            # The extension's worker drives automatic adaptation itself, without the panel in front.
            self.config['autoAdapt'] = True
        if self.auto_follow:
            # ...and keeps a follow recording running across every tab for the session the panel has selected.
            self.config['autoFollow'] = True
        if self.adapt_relaunch:
            # The worker never selects a fresh session: the launcher restarts the cloud browser on it.
            self.config['adaptRelaunch'] = True
        # The default for the panel's "Fill the stand-in card automatically" toggle (--no-card-autofill turns it off).
        self.config['cardAutofill'] = bool(card_autofill)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @staticmethod
    def recorder_log(line, out=None):
        """The recorder's state lines go to stdout, which the kit sends to the private helper log."""
        print(line, file=out or sys.stdout, flush=True)

    def announce_adapted(self, result, run, out=None):
        """Relaunch mode: tell the launcher once, on stdout, which fresh session a follow capture was adapted onto.

        Exactly `AWG_ADAPTED_SESSION=RS…`, flushed, once per result, only for an 'adapted' follow result whose
        session differs from the recording's own. Nothing else of the result is printed."""
        if not self.adapt_relaunch or not isinstance(result, dict) or result.get('status') != 'adapted':
            return
        if not run.get('follow'):
            return
        sid = (result.get('session') or {}).get('id')
        if not isinstance(sid, str) or not re.fullmatch(r'RS[A-Za-z0-9]+', sid) or sid == run.get('sessionId'):
            return
        key = (run.get('captureId'), sid)
        if key in self.relaunch_announced:
            return
        self.relaunch_announced.add(key)
        print(f'AWG_ADAPTED_SESSION={sid}', file=out or sys.stdout, flush=True)

    def card_session(self, environment, sid):
        """Whether the saved session holds a card-number stand-in (formats only; values are never read out)."""
        if not isinstance(sid, str) or not re.fullmatch(r'RS[A-Za-z0-9]+', sid):
            return False
        try:
            catalog = self.registry.get(environment)
            attributes = json.loads(Path(catalog.saved(sid)).read_text())['data']['attributes']
        except Exception:
            return False
        return any(isinstance(row, dict) and row.get('format') == 'card_number'
                   for key in ('session_aliases', 'tokens') for row in attributes.get(key) or [])

    def workflow(self, environment):
        with self.adapt_lock:
            if environment not in self.adapt_workflows:
                self.adapt_workflows[environment] = self.adapt_factory(environment)
            return self.adapt_workflows[environment]

    def automatic_adapt(self, capture_id, log=None, environment=None, cancel=None):
        """The recorder's adapt callable: the workflow's automatic path in the recording's environment.
        `cancel` (a threading.Event for this one call) is passed when the workflow's automatic() accepts it."""
        workflow = self.workflow(environment if environment in ENVIRONMENTS else self.registry.default)
        extra = {}
        if cancel is not None:
            try:
                if 'cancel' in inspect.signature(workflow.automatic).parameters: extra['cancel'] = cancel
            except (TypeError, ValueError):
                pass
        return workflow.automatic(capture_id, log=log, **extra)

    @staticmethod
    def adapt_options(options, allowed):
        if not isinstance(options, dict) or set(options) - allowed or 'captureId' not in options:
            raise AdaptError('Save a recording, then adapt it.')
        if not isinstance(options['captureId'], str) or not re.fullmatch(r'CAP[a-f0-9]{32}', options['captureId']):
            raise AdaptError('Save a recording, then adapt it.')
        return options

    def adapt_call(self, environment, method, *args, **kwargs):
        try:
            workflow = self.workflow(environment)
        except Exception:
            raise AdaptError('Adapter drafting is unavailable in this helper. Update the kit and restart it.', 503) from None
        try:
            return getattr(workflow, method)(*args, **kwargs)
        except AdaptError:
            raise
        except ValueError as error:
            raise AdaptError(str(error)[:400] or 'The recording could not be adapted.') from None
        except Exception:
            raise AdaptError('The recording could not be adapted. Check the local helper and the saved recording.', 503) from None

    def adapt_recording(self, environment, options):
        options = self.adapt_options(options, {'captureId', 'name'})
        name = options.get('name')
        if name is not None and (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}', name)):
            raise AdaptError('Adapter name: 1-63 letters, digits, spaces, dots, dashes or underscores.')
        profile = self.adapt_call(environment, 'profile', options['captureId'])
        draft = self.adapt_call(environment, 'draft', options['captureId'], name=name)
        return adapt_summary({'captureId': options['captureId'], 'profile': profile, 'draft': draft},
                             environment, self.adapter_deploy, self.adapt_relaunch)

    def adapt_deploy(self, environment, options):
        if not self.adapter_deploy:
            raise AdaptError(ADAPT_DEPLOY_OFF, 403)
        if environment not in ('sandbox', 'dev'):
            raise AdaptError('Adapters are deployed only to Sandbox from this panel.', 403)
        options = self.adapt_options(options, {'captureId', 'enable', 'requestId', 'expected'})
        rid, expected = options.get('requestId'), options.get('expected')
        if (not isinstance(rid, str) or not re.fullmatch(r'[a-f0-9-]{36}', rid) or not isinstance(options.get('enable', False), bool)
                or (expected is not None and (not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected)))):
            raise AdaptError('Refresh the panel before deploying.')
        # Deploy exactly the draft the panel showed: deploy() refuses when the digest changed. Older workflows
        # without the parameter deploy without the check.
        pin = {}
        if expected is not None:
            try:
                if 'expected' in inspect.signature(self.workflow(environment).deploy).parameters:
                    pin = {'expected': expected}
            except (TypeError, ValueError):
                pass
            except Exception:
                raise AdaptError('Adapter drafting is unavailable in this helper. Update the kit and restart it.', 503) from None
        with self.adapt_lock:
            if rid in self.adapt_jobs:
                prior = self.adapt_jobs[rid]
                if prior['captureId'] != options['captureId'] or prior['environment'] != environment:
                    raise AdaptError('This request ID belongs to another deployment. Refresh the panel.', 409)
                return json.loads(json.dumps(prior))
            if any(job['captureId'] == options['captureId'] and job['status'] == 'running' for job in self.adapt_jobs.values()):
                raise AdaptError('A deployment for this recording is already running.', 409)
            # Bounded: drop the oldest finished jobs first; running jobs are never dropped.
            finished = [key for key, job in self.adapt_jobs.items() if job['status'] != 'running']
            while len(self.adapt_jobs) >= ADAPT_JOBS and finished:
                self.adapt_jobs.pop(finished.pop(0))
            job = {'requestId': rid, 'captureId': options['captureId'], 'environment': environment, 'status': 'running'}
            self.adapt_jobs[rid] = job
            view = json.loads(json.dumps(job))

        def run():
            try:
                summary = deploy_summary(self.adapt_call(environment, 'deploy', options['captureId'],
                                                         enable=options.get('enable', False), **pin))
                if summary.get('status') == 'deployed':
                    result = {'status': 'deployed', 'result': summary}
                else:
                    # Stopped or unconfirmed: report what was created so the developer can inspect it; never retry.
                    result = {'status': 'failed', 'result': summary, 'error': _text(summary.get('message'), 400)
                              or 'The deployment did not finish. Check Agent Web Gateway Config before deploying again.'}
            except AdaptError as error:
                result = {'status': 'failed', 'error': str(error)}
            with self.adapt_lock:
                job.update(result)
        # A daemon thread: helper shutdown never waits on a deployment (the workflow's cancel stops it between steps).
        threading.Thread(target=run, daemon=True, name='awg-adapter-deploy').start()
        return view

    def adapt_status(self, environment, rid):
        with self.adapt_lock:  # The worker updates the job under the same lock.
            job = self.adapt_jobs.get(rid)
            if not job or job['environment'] != environment:
                raise AdaptError('Unknown deployment. Refresh the panel.', 404)
            return json.loads(json.dumps(job))

    def cancel_adapt(self):
        """Ask every workflow to stop a running adaptation between steps (helper shutdown)."""
        with self.adapt_lock:
            workflows = list(self.adapt_workflows.values())
        for workflow in workflows:
            cancel = getattr(workflow, 'cancel', None)  # AdapterWorkflow.cancel(), when the workflow has it.
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        with self.adapt_lock:
            deploying = any(job['status'] == 'running' for job in self.adapt_jobs.values())
        if deploying:
            self.cancel_adapt()  # A panel deployment stops between steps; its daemon thread never blocks exit.
        self.file_picker.close()
        self.recording.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--session', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--owner-pid', type=int, required=True)
    parser.add_argument('--egress-profile', type=Path)
    parser.add_argument('--tokenizer-socket', type=Path)
    parser.add_argument('--capture-profile', type=Path)
    parser.add_argument('--slot-file', type=Path)
    parser.add_argument('--recording-browser-url')
    parser.add_argument('--captures-directory', type=Path)
    parser.add_argument('--repair-policy', type=Path, help='Private local DEV automatic-repair policy')
    parser.add_argument('--adapter-deploy', action='store_true', help='Allow the panel to deploy drafted adapters to Sandbox')
    parser.add_argument('--auto-adapt', action='store_true', help='Adapt recordings automatically when card traffic appears')
    args = parser.parse_args()
    os.umask(0o077)
    server = CatalogServer(args.session, Catalog(args.session, egress_file=args.egress_profile, tokenizer_socket=args.tokenizer_socket, capture_profile=args.capture_profile, slot_file=args.slot_file),
                           recording_browser_url=args.recording_browser_url, captures_directory=args.captures_directory, repair_policy=args.repair_policy,
                           adapter_deploy=args.adapter_deploy, auto_adapt=args.auto_adapt)
    args.output.write_text(json.dumps(server.config))
    args.output.chmod(0o600)
    print('Local session catalog ready', flush=True)
    try:
        while True:
            time.sleep(5)
            try:
                os.kill(args.owner_pid, 0)
            except ProcessLookupError:
                break
    finally:
        server.close()
        args.output.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
