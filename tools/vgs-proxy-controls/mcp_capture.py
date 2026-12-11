"""Selected-tab HAR recorder. Captured headers and bodies are intentionally unredacted."""
import asyncio
import base64
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import uuid
from urllib.parse import parse_qsl, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from awg_dev_api import NoRedirect
from mcp_gateway import loopback_url
from session_operations import private_json


def now():
    return datetime.now(timezone.utc).isoformat()


def encoded_body(data):
    try:
        return {'text': data.decode('utf-8')}
    except UnicodeDecodeError:
        return {'text': base64.b64encode(data).decode('ascii'), 'encoding': 'base64'}


def bare_url(url):
    """A URL without credentials, query or fragment; None when there is nothing to report."""
    if not url: return None
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https'): return url.split('?', 1)[0].split('#', 1)[0][:200]
    return f'{parts.scheme}://{parts.hostname or ""}{":" + str(parts.port) if parts.port else ""}{parts.path}'


def url_origin(url):
    parts = urlsplit(url or '')
    if parts.scheme not in ('http', 'https') or not parts.hostname: return None
    return f'{parts.scheme}://{parts.hostname}{":" + str(parts.port) if parts.port else ""}'


def frame_fields(request):
    # request.frame raises for service-worker and some detached requests; attribution is best-effort.
    try:
        frame = request.frame
        parent = frame.parent_frame
        return {'_frameUrl': bare_url(frame.url), '_frameParentUrl': bare_url(parent.url) if parent else None,
                '_frameIsMain': parent is None}
    except Exception:
        return {'_frameUrl': None, '_frameParentUrl': None, '_frameIsMain': None}


# Attribute data only. Never read .value or any typed content.
FRAME_INPUTS_JS = """(limit) => {
  const names = ['type', 'name', 'id', 'autocomplete', 'placeholder', 'aria-label', 'inputmode', 'maxlength'];
  const all = Array.from(document.querySelectorAll('input, select, textarea'));
  return {count: all.length, inputs: all.slice(0, limit).map(el => {
    const row = {tag: el.tagName.toLowerCase()};
    for (const name of names) {
      const value = el.getAttribute(name);
      if (value !== null) row[name] = value.slice(0, 120);
    }
    const data = {};
    for (const attr of Array.from(el.attributes)) {
      if (attr.name.startsWith('data-') && Object.keys(data).length < 20) data[attr.name.slice(0, 60)] = attr.value.slice(0, 60);
    }
    if (Object.keys(data).length) row.data = data;
    return row;
  })};
}"""
MAX_FRAMES, MAX_FRAME_INPUTS = 50, 200
FRAME_DEBOUNCE = 1.0  # Seconds after a frame attaches or navigates before the inventory is refreshed.


async def frame_inventory(page):
    """Every frame of a page (capped), each with origin details and input attributes; unreadable frames get `error`."""
    main = page.main_frame
    main_origin = url_origin(main.url)
    rows = []
    for frame in page.frames[:MAX_FRAMES]:
        parent = frame.parent_frame
        origin = url_origin(frame.url)
        row = {'url': bare_url(frame.url), 'origin': origin, 'parentOrigin': url_origin(parent.url) if parent else None,
               'parentUrl': bare_url(parent.url) if parent else None,
               'crossOrigin': frame is not main and origin != main_origin, 'name': (frame.name or '')[:120], 'inputs': []}
        try:
            found = await asyncio.wait_for(frame.evaluate(FRAME_INPUTS_JS, MAX_FRAME_INPUTS), timeout=5)
            row['inputs'] = found['inputs']
            if found['count'] > len(found['inputs']): row['inputsOmitted'] = found['count'] - len(found['inputs'])
        except Exception:
            row['error'] = True
        rows.append(row)
    return rows


def recordable_page(url):
    """A page a follow capture attaches to: http(s), or blank before its first navigation. Never extension,
    DevTools or other browser-internal pages."""
    scheme = urlsplit(url or '').scheme
    return scheme in ('http', 'https') or (url or '') in ('', 'about:blank')


MAX_UNION_FRAMES = 200  # Frames a recording's cumulative inventory keeps (several pages, long browsing).


def has_card_fields(row):
    try:
        from checkout_profile import classify_field
    except ImportError:
        return False
    return any(classify_field(attrs) for attrs in row.get('inputs') or [])


def _protected(union):
    """Frames with card fields and every ancestor of one: never evicted for a frame without card fields."""
    keep = set()
    for key, row in union.items():
        if has_card_fields(row):
            while key and key not in keep:
                keep.add(key)
                key = (union.get(key) or {}).get('parentUrl')
    return keep


def merge_frames(union, rows):
    """Merge one inventory into a recording's cumulative one, keyed by bare frame URL.

    Inputs are unioned (a frame that once had card fields keeps them); an unreadable frame never erases what an
    earlier read found. At MAX_UNION_FRAMES the oldest frame without card fields (and not an ancestor of one) makes
    room; a frame with card fields is never the one dropped."""
    for row in rows or []:
        key = row.get('url')
        if not key: continue
        known = union.get(key)
        if known is None:
            if len(union) >= MAX_UNION_FRAMES:
                protected = _protected(union)
                victim = next((k for k in union if k not in protected), None)
                if victim is None: continue  # Everything held is card evidence: keep it.
                del union[victim]
            union[key] = {**row, 'inputs': list(row.get('inputs') or [])}
            continue
        if row.get('error'):
            continue
        seen = {json.dumps(item, sort_keys=True) for item in known['inputs']}
        for item in row.get('inputs') or []:
            if len(known['inputs']) >= MAX_FRAME_INPUTS: break
            if json.dumps(item, sort_keys=True) not in seen:
                known['inputs'].append(item)
                seen.add(json.dumps(item, sort_keys=True))
        known.pop('error', None)
        for field in ('origin', 'parentOrigin', 'parentUrl', 'crossOrigin', 'name'):
            if row.get(field) is not None: known[field] = row[field]
    return union


def body_allowed(data, meta, request=False):
    # A follow capture gives request bodies their own allowance, which responses cannot consume: the card
    # request's body must survive a page full of large responses. Otherwise one total covers both.
    own = request and 'maxRequestBodyBytes' in meta
    used, limit = ('capturedRequestBodyBytes', 'maxRequestBodyBytes') if own else ('capturedBodyBytes', 'maxTotalBodyBytes')
    if len(data) > meta['maxBodyBytes'] or meta[used] + len(data) > meta[limit]:
        meta['bodyErrors'] += 1
        return False
    meta[used] += len(data)
    return True


# Response bodies a follow capture does not keep: they carry no card or key material and would eat its budget.
FOLLOW_SKIP_RESPONSE_TYPES = ('image', 'font', 'media', 'stylesheet')
FOLLOW_REQUEST_BUDGET = 25000000  # Bytes of request bodies per follow capture.


def cookies(headers, response=False):
    # Preserve the exact Cookie/Set-Cookie headers; these parsed rows are convenience only.
    from http.cookies import SimpleCookie
    rows = []
    for h in headers:
        if h['name'].lower() != ('set-cookie' if response else 'cookie'): continue
        parsed = SimpleCookie()
        try: parsed.load(h['value'])
        except Exception: continue
        for name, value in parsed.items():
            row = {'name': name, 'value': value.value}
            if response:
                row.update(httpOnly=bool(value['httponly']), secure=bool(value['secure']))
                for key in ('path', 'domain'):
                    if value[key]: row[key] = value[key]
                if value['expires']:
                    from email.utils import parsedate_to_datetime
                    try: row['expires'] = parsedate_to_datetime(value['expires']).isoformat()
                    except (ValueError, TypeError, OverflowError): pass
            rows.append(row)
    return rows


class CaptureStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)

    def path(self, capture_id):
        if not re.fullmatch(r'CAP[a-f0-9]{32}', capture_id):
            raise ValueError('Invalid capture ID.')
        path = self.directory / (capture_id + '.har')
        if path.is_symlink(): raise ValueError('Capture files must not be symlinks.')
        return path

    def write(self, capture_id, har):
        private_json(self.path(capture_id), har)

    def read(self, capture_id):
        return json.loads(self.path(capture_id).read_text())

    def listing(self):
        rows = []
        for path in sorted(self.directory.glob('CAP*.har'), reverse=True):
            if not re.fullmatch(r'CAP[a-f0-9]{32}', path.stem) or path.is_symlink(): continue
            har = self.read(path.stem)
            # The frame inventory stays in the HAR; listings carry only its size.
            meta = {key: value for key, value in har['log']['_capture'].items() if key != 'frames'}
            if 'frames' in har['log']['_capture']: meta['frameCount'] = len(har['log']['_capture']['frames'] or [])
            rows.append({'captureId': path.stem, **meta, 'entries': len(har['log']['entries'])})
        return sorted(rows, key=lambda row: row.get('startedAt', ''), reverse=True)


class BrowserNotReady(ValueError):
    """The cloud browser's connect address is not available yet; retry later. Never carries the address."""


NOT_READY = 'The cloud browser is not ready yet. Recording starts when it is.'
LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '::1')


def read_connect_file(path):
    """The cloud browser's DevTools websocket address from a private one-line file, read at every attach.

    Only wss://, or ws:// to this machine (tests). The address controls the browser: it is returned to the
    caller for connect_over_cdp only, and no error raised here contains it."""
    try:
        address = Path(path).read_text().strip()
    except OSError:
        raise BrowserNotReady(NOT_READY) from None
    if not address or '\n' in address:
        raise BrowserNotReady(NOT_READY)
    try:
        parsed = urlsplit(address)
        host = parsed.hostname
    except ValueError:
        raise BrowserNotReady(NOT_READY) from None
    if not host or not (parsed.scheme == 'wss' or (parsed.scheme == 'ws' and host in LOOPBACK_HOSTS)):
        raise BrowserNotReady('The cloud browser connect address is not a secure websocket address.')
    return address


class BrowserCapture:
    def __init__(self, endpoint, directory, *, url_filter=None, connect_file=None):
        # connect_file: a cloud browser (Kernel, Browserbase) instead of a local DevTools port.
        self.connect_file = Path(connect_file) if connect_file else None
        self.endpoint = None if self.connect_file else loopback_url(endpoint)
        self.store = CaptureStore(directory)
        self.url_filter = url_filter
        self.playwright = self.browser = self.selected = self.recording = None
        self.pages = {}
        self.last_frames = []
        self.lock = asyncio.Lock()

    async def connect(self):
        if self.browser and self.browser.is_connected(): return
        if self.recording:
            # A capture kept in memory (follow mode) is not written here: only its owner decides to save it.
            await self.stop('browser-disconnected', save=self.recording['persist'])
        if self.playwright: await self.playwright.stop()
        self.playwright = self.browser = None
        if self.connect_file:
            await self.connect_remote()
            return
        from playwright.async_api import async_playwright
        self.playwright = await async_playwright().start()
        # CDP is local; a dedicated profile is required. No proxy mode is changed.
        def debugging_socket():
            opener = build_opener(ProxyHandler({}), NoRedirect())
            with opener.open(Request(self.endpoint + '/json/version'), timeout=10) as response:
                value = json.loads(response.read(65536))
            address = value['webSocketDebuggerUrl']
            parsed = urlsplit(address)
            if (parsed.scheme != 'ws' or parsed.hostname != '127.0.0.1' or parsed.port != urlsplit(self.endpoint).port
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or not parsed.path.startswith('/devtools/browser/')):
                raise ValueError('The browser returned an unexpected debugging endpoint.')
            return address
        self.browser = await self.playwright.chromium.connect_over_cdp(await asyncio.to_thread(debugging_socket), timeout=10000)
        self.pages = {}
        self.selected = None

    async def connect_remote(self):
        """Attach to the cloud browser named in the connect file (re-read every time: a restarted browser has a new
        address). Disconnecting later only drops this client; the browser itself is never closed from here."""
        address = read_connect_file(self.connect_file)
        from playwright.async_api import async_playwright
        try:
            self.playwright = await async_playwright().start()
            self.browser = await self.playwright.chromium.connect_over_cdp(address, timeout=20000)
        except Exception:
            # Playwright's error text can contain the address: report none of it.
            if self.playwright:
                try: await self.playwright.stop()
                except Exception: pass
            self.playwright = self.browser = None
            raise BrowserNotReady(NOT_READY) from None
        finally:
            del address
        self.pages = {}
        self.selected = None

    async def tabs(self):
        await self.connect()
        rows = []
        live = [p for c in self.browser.contexts for p in c.pages if not p.is_closed() and urlsplit(p.url).scheme in ('http', 'https')]
        self.pages = {key: page for key, page in self.pages.items() if page in live}
        for page in live:
            key = next((key for key, known in self.pages.items() if known is page), None)
            if not key:
                key = 'TAB' + uuid.uuid4().hex
                self.pages[key] = page
            rows.append({'tabId': key, 'url': page.url, 'title': await page.title(), 'selected': key == self.selected})
        return rows

    async def select(self, tab_id):
        await self.tabs()
        if self.recording: raise ValueError('Stop the current capture before changing tabs.')
        if tab_id not in self.pages: raise ValueError('Tab is unavailable. List tabs again.')
        self.selected = tab_id
        return {'tabId': tab_id, 'url': self.pages[tab_id].url}

    def page(self, allow_blank=False):
        page = self.pages.get(self.selected)
        if not page or page.is_closed(): raise ValueError('Select an available HTTP or HTTPS tab first.')
        if urlsplit(page.url).scheme not in ('http', 'https') and not (allow_blank and page.url == 'about:blank'):
            raise ValueError('The selected tab is no longer an HTTP or HTTPS page.')
        return page

    async def start(self, max_entries=2000, max_body_bytes=20000000, max_total_body_bytes=100000000, *,
                    follow=False, persist=True, frames=None):
        """Record the selected tab; with follow=True, every http(s) page of the browser, including tabs and popups
        opened later (never extension or DevTools pages). persist=False keeps the capture in memory until
        stop(save=True) writes it once: nothing reaches the disk for a capture that is discarded."""
        await self.connect()
        if self.recording: raise ValueError('A capture is already running. Stop it first.')
        if (not 1 <= max_entries <= 10000 or not 1 <= max_body_bytes <= 100000000
                or not 1 <= max_total_body_bytes <= 500000000):
            raise ValueError('Capture limits are out of range.')
        page = None if follow else self.page(allow_blank=True)
        capture_id = 'CAP' + uuid.uuid4().hex
        meta = {'tabId': None if follow else self.selected, 'url': '' if follow else page.url, 'startedAt': now(),
                'state': 'recording', 'unredacted': True, 'maxEntries': max_entries, 'maxBodyBytes': max_body_bytes,
                'maxTotalBodyBytes': max_total_body_bytes, 'capturedBodyBytes': 0,
                'omittedRequests': 0, 'excludedRequests': 0, 'bodyErrors': 0}
        if follow:
            meta.update(follow=True, maxRequestBodyBytes=min(FOLLOW_REQUEST_BUDGET, max_total_body_bytes),
                        capturedRequestBodyBytes=0)
        har = {'log': {'version': '1.2', 'creator': {'name': 'Agent Web Gateway Testing', 'version': '1.8.1'},
                       'pages': [], 'entries': [], '_capture': meta}}
        record = {'id': capture_id, 'har': har, 'requests': {}, 'tasks': set(), 'page': page, 'pages': {},
                  'contexts': [], 'follow': follow, 'persist': persist, 'pageCount': 0,
                  # frames: a union carried over from an earlier capture of the same session (follow mode).
                  'frames': merge_frames({}, deepcopy(frames or [])), 'frameRefresh': None, 'checkpoint': None}
        self.recording = record

        def task(coro):
            pending = asyncio.create_task(coro)
            record['tasks'].add(pending)
            pending.add_done_callback(record['tasks'].discard)

        def frame_changed(_frame=None):
            # Debounced: a burst of frame events refreshes the cumulative inventory once.
            record['frameDirty'] = True
            if record['frameRefresh'] and not record['frameRefresh'].done(): return
            async def refresh_while_dirty():
                while record.get('frameDirty'):
                    record['frameDirty'] = False
                    await self.refresh_frames(record, delay=FRAME_DEBOUNCE)
            record['frameRefresh'] = asyncio.create_task(refresh_while_dirty())

        def attach(target, force=False):
            if target in record['pages'] or target.is_closed() or not (force or recordable_page(target.url)): return
            record['pageCount'] += 1
            marker = f"P{record['pageCount']}"  # Which page of a follow capture sent the request.

            def request_started(request):
                if urlsplit(request.url).scheme not in ('http', 'https'): return
                if self.url_filter and not self.url_filter(request.url):
                    meta['excludedRequests'] += 1
                    return
                if len(har['log']['entries']) >= max_entries:
                    meta['omittedRequests'] += 1
                    return
                entry = {'startedDateTime': now(), 'time': 0, 'request': {'method': request.method, 'url': request.url,
                    'httpVersion': '', 'headers': [], 'queryString': [{'name': k, 'value': v} for k, v in parse_qsl(urlsplit(request.url).query, keep_blank_values=True)],
                    'cookies': [], 'headersSize': -1, 'bodySize': -1},
                    'response': {'status': 0, 'statusText': '', 'httpVersion': '', 'headers': [], 'cookies': [],
                        'content': {'size': 0, 'mimeType': ''}, 'redirectURL': '', 'headersSize': -1, 'bodySize': -1},
                    'cache': {}, 'timings': {'send': 0, 'wait': 0, 'receive': 0},
                    '_requestId': 'REQ' + uuid.uuid4().hex, '_resourceType': request.resource_type, '_state': 'pending',
                    **frame_fields(request)}
                if follow: entry['_page'] = marker
                har['log']['entries'].append(entry)
                record['requests'][request] = entry
                task(self.request_details(request, entry, meta))

            def request_finished(request):
                if request in record['requests']: task(self.finish(request, record['requests'][request], meta))

            def request_failed(request):
                if request in record['requests']:
                    entry = record['requests'][request]
                    entry.update(_state='failed', _error=request.failure or 'Request failed')
                    task(self.finish(request, entry, meta, failed=True))

            def page_closed():
                if follow:
                    detach(target)  # The other pages keep recording.
                else:
                    meta['tabClosed'] = True

            listeners = {'request': request_started, 'requestfinished': request_finished,
                         'requestfailed': request_failed, 'close': page_closed,
                         'frameattached': frame_changed, 'framenavigated': frame_changed}
            for event, listener in listeners.items(): target.on(event, listener)
            record['pages'][target] = listeners
            frame_changed()  # The frames already present on this page.

        def detach(target):
            for event, listener in (record['pages'].pop(target, None) or {}).items():
                try: target.remove_listener(event, listener)
                except Exception: pass

        record['detach'] = detach
        if follow:
            for context in self.browser.contexts:
                context.on('page', attach)  # New tabs and popups.
                record['contexts'].append((context, attach))
                for existing in list(context.pages): attach(existing)
        else:
            attach(page, force=True)
        if persist:
            # Save a checkpoint immediately. On an unclean shutdown it is explicitly incomplete.
            self.store.write(capture_id, har)
            async def checkpoint():
                while True:
                    await asyncio.sleep(5)
                    try:
                        meta['checkpointAt'] = now()
                        self.store.write(capture_id, har)
                    except OSError:
                        meta['checkpointError'] = True
            record['checkpoint'] = asyncio.create_task(checkpoint())
        return {'captureId': capture_id, **meta}

    async def frames(self):
        """Frames of the selected tab with input attributes (never values). Unreadable frames carry `error`.
        While recording: the cumulative inventory of every frame seen so far on every recorded page, refreshed now."""
        record = self.recording
        if not record:
            return await frame_inventory(self.page())
        seen = await self.refresh_frames(record)
        rows = deepcopy(list(record['frames'].values()))
        for row in rows:
            # `present`: in the pages right now. The union also keeps frames that have gone (for the saved decision).
            row['present'] = row['url'] in seen
        return rows

    async def refresh_frames(self, record, delay=0):
        """Merge fresh inventories of the recorded pages into the recording's union; failures keep what is there.
        Returns the frame URLs read in the pages now."""
        if delay: await asyncio.sleep(delay)
        seen = set()
        for target in list(record['pages']):
            try:
                if target.is_closed() or (record['follow'] and not recordable_page(target.url)): continue
                rows = await asyncio.wait_for(frame_inventory(target), timeout=15)
                seen.update(row['url'] for row in rows if row.get('url'))
                merge_frames(record['frames'], rows)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return seen

    async def request_details(self, request, entry, meta):
        try:
            headers = await request.headers_array()
            entry['request'].update(headers=headers, cookies=cookies(headers))
            data = request.post_data_buffer
            if data is not None:
                entry['request']['bodySize'] = len(data)
                mime = next((h['value'] for h in headers if h['name'].lower() == 'content-type'), '')
                if not body_allowed(data, meta, request=True):
                    entry['request']['_bodyError'] = 'Body exceeds configured per-body or total capture limit'
                else:
                    body = encoded_body(data)
                    if 'encoding' in body: body['_encoding'] = body.pop('encoding')
                    entry['request']['postData'] = {'mimeType': mime, **body}
        except Exception:
            entry['request']['_captureError'] = 'Browser could not supply complete request headers or body'

    async def finish(self, request, entry, meta, failed=False):
        try:
            response = await request.response()
            if response:
                headers = await response.headers_array()
                target = entry['response']
                target.update(status=response.status, statusText=response.status_text, headers=headers,
                    cookies=cookies(headers, True), redirectURL=next((h['value'] for h in headers if h['name'].lower() == 'location'), ''))
                target['content']['mimeType'] = next((h['value'] for h in headers if h['name'].lower() == 'content-type'), '')
                if meta.get('follow') and request.resource_type in FOLLOW_SKIP_RESPONSE_TYPES:
                    target['content']['_omitted'] = 'Response body not kept for this resource type in follow mode'
                else:
                    try:
                        data = await response.body()
                        target['content']['size'] = len(data)
                        if body_allowed(data, meta):
                            target['content'].update(encoded_body(data))
                        else:
                            target['content']['_error'] = 'Body exceeds configured per-body or total capture limit'
                    except Exception:
                        target['content']['_error'] = 'Body unavailable (redirect, closed tab, browser eviction, or configured size limit)'
                        meta['bodyErrors'] += 1
            timing = request.timing
            end = max(0, timing.get('responseEnd', 0))
            start = max(0, timing.get('requestStart', 0))
            received = max(start, timing.get('responseStart', start))
            entry.update(time=end, timings={'send': 0, 'wait': received - start, 'receive': max(0, end - received), 'blocked': start})
            entry['_state'] = 'failed' if failed else 'finished'
        except Exception:
            entry.update(_state='incomplete', _error='Browser disconnected or request details unavailable')

    async def stop(self, reason='stopped', save=True):
        """Finish the capture. save=False discards it: nothing is written, and an earlier checkpoint is removed."""
        record = self.recording
        if not record: raise ValueError('No capture is running.')
        attached = list(record['pages'])
        for target in attached: record['detach'](target)
        for context, listener in record['contexts']:
            try: context.remove_listener('page', listener)
            except Exception: pass
        if record['checkpoint']:
            record['checkpoint'].cancel()
            await asyncio.gather(record['checkpoint'], return_exceptions=True)
        if record['tasks']:
            _, pending = await asyncio.wait(list(record['tasks']), timeout=10)
            for task in pending: task.cancel()
            if pending: await asyncio.gather(*pending, return_exceptions=True)
        for entry in record['har']['log']['entries']:
            if entry['_state'] == 'pending':
                entry.update(_state='incomplete', _error='Capture stopped before request completed')
        meta = record['har']['log']['_capture']
        refresh = record.get('frameRefresh')
        if refresh and not refresh.done():
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        read = False
        if save:
            pages = [record['page']] if record['page'] is not None else []
            pages += [target for target in attached if target not in pages]
            try:
                for target in pages:
                    if not target.is_closed() and (not record['follow'] or recordable_page(target.url)):
                        merge_frames(record['frames'], await asyncio.wait_for(frame_inventory(target), timeout=15))
                        read = True
            except Exception:
                meta['framesError'] = 'Frame inventory unavailable'
        # Every frame seen during the recording, not only the pages as they are now (they may have moved on).
        if record['frames'] or read:
            meta['frames'] = list(record['frames'].values())
        meta.update(state=reason, stoppedAt=now())
        meta['incompleteEntries'] = sum(e['_state'] in ('pending', 'incomplete') for e in record['har']['log']['entries'])
        path = self.store.path(record['id'])
        if save:
            self.store.write(record['id'], record['har'])
        else:
            path.unlink(missing_ok=True)
        self.recording = None
        self.last_frames = list(record['frames'].values())  # For a follow rollover that carries them on.
        summary = {key: value for key, value in meta.items() if key != 'frames'}
        if 'frames' in meta: summary['frameCount'] = len(meta['frames'])
        return {'captureId': record['id'], 'path': str(path) if save else None, 'saved': save,
                'entries': len(record['har']['log']['entries']), **summary}

    def status(self):
        if not self.recording: return {'recording': False, 'selectedTab': self.selected}
        return {'recording': True, 'captureId': self.recording['id'],
                'entries': len(self.recording['har']['log']['entries']), **self.recording['har']['log']['_capture']}

    async def close(self):
        if self.recording: await self.stop('mcp-disconnected', save=self.recording['persist'])
        # Disconnect Playwright; never close the user's browser or its tabs.
        if self.playwright: await self.playwright.stop()
