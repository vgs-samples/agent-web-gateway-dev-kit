"""Panel-owned recording lifecycle; does not require an MCP client or account access."""
import asyncio
import json
from copy import deepcopy
import inspect
from pathlib import Path
import threading
import time
import re
import uuid
from urllib.parse import urlsplit, urlunsplit

from capture_preferences import har_recording_filter
from mcp_capture import BrowserCapture, BrowserNotReady


class RecordingError(ValueError):
    pass


def test_address(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise RecordingError('Enter an HTTP or HTTPS test address.')
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
                or any(c.isspace() for c in value) or not har_recording_filter().match(value)):
            raise ValueError()
        parsed.port
    except ValueError:
        raise RecordingError('Enter a merchant HTTP or HTTPS address without credentials. Local helper and VGS tokenization pages are excluded.') from None
    return value


def display_address(value):
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', ''))


class TestRecording:
    """One recorder per helper, shared by every panel tab. HTTP methods return promptly."""
    __test__ = False

    def __init__(self, endpoint, directory, *, browser_factory=BrowserCapture, url_filter=None, profile=None, repair=None,
                 adapt=None, adapt_cancel=None, auto_start=None, adapt_interval=3, adapt_max_interval=30,
                 auto_follow=False, follow_max_age=600, connect_file=None, relaunch=False, on_terminal=None, log=None):
        self.endpoint, self.directory = endpoint, Path(directory)
        # A cloud browser (Kernel, Browserbase): its DevTools address is read from this file at every attach.
        self.connect_file = Path(connect_file) if connect_file else None
        # Relaunch mode: the launcher restarts the cloud browser on a fresh session; on_terminal(result, run) is told
        # of every final automatic result (it prints the launcher's marker).
        self.relaunch, self.on_terminal = bool(relaunch), on_terminal
        self.attach_backoff = {'delay': 0, 'nextAt': 0, 'identity': None}  # Cloud-browser attach retries.
        # log(line): one line per change of state, reason or automatic result (the private helper log).
        self.log, self.log_signature = log, None
        self.profile = Path(profile) if profile else None
        self.repair = repair
        self.repair_tasks = set()
        # Automatic adaptation: adapt(capture_id, log=None, environment=None) -> result dict. Never touches the browser.
        # adapt_cancel() asks a running adaptation to stop between steps (helper shutdown).
        self.adapt, self.adapt_cancel = adapt, adapt_cancel
        self.adapt_interval, self.adapt_max_interval = adapt_interval, adapt_max_interval
        self.adapt_threads, self.adapt_tasks = set(), set()
        self.adapt_run = None
        # Follow mode (./awg start and ./awg adapt in Sandbox): one capture at a time across every page of the browser, started and rolled over
        # here, for the session the panel reports. Needs automatic adaptation.
        self.auto_follow = bool(auto_follow and adapt)
        self.follow_target, self.follow_paused, self.follow_reason = None, False, None
        self.follow_max_age = follow_max_age
        self.follow_lock = asyncio.Lock()
        self.follow_future = self.follow_seed = None
        self.closing = False
        # Whether the adapt callable takes a per-call cancel Event (stops one check, e.g. on pause).
        try:
            self.adapt_cancellable = adapt is not None and 'cancel' in inspect.signature(adapt).parameters
        except (TypeError, ValueError):
            self.adapt_cancellable = False
        try:
            # Superseded by follow mode: the launch address is offered only without it.
            self.auto_start = (display_address(test_address(auto_start))
                               if adapt and auto_start and not self.auto_follow else None)
        except RecordingError:
            self.auto_start = None
        self.browser_factory = browser_factory
        self.url_filter = url_filter or (lambda url: bool(har_recording_filter().match(url)))
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name='awg-test-recording')
        self.lock = threading.Lock()
        self.stop_lock = asyncio.Lock()
        self.snapshot = {'state': 'idle', 'recording': False, 'entries': 0}
        self.browser = None
        self.operation = None
        self.monitor = None
        self.thread.start()

    def status(self):
        with self.lock:
            value = deepcopy(self.snapshot)
            if self.adapt:
                value['autoAdapt'] = True
                # The launch address, offered once so the panel can attach to that tab without a click.
                if self.auto_start and value['state'] == 'idle': value['autoStart'] = {'url': self.auto_start}
            if self.auto_follow:
                value['followMode'] = {'paused': self.follow_paused, 'reason': self.follow_reason,
                                       'sessionId': (self.follow_target or {}).get('sessionId')}
            if self.relaunch:
                value['adaptRelaunch'] = True  # The panel never switches sessions; the launcher restarts the browser.
        if not self.endpoint and not self.connect_file and self.profile and not (self.profile / 'DevToolsActivePort').is_file():
            value['setupRequired'] = 'Relaunch this test browser with recording support. Its current launch has no recording connection.'
        return value

    def update(self, **values):
        with self.lock:
            self.snapshot.update(values)

    @staticmethod
    def _log_text(value, limit=300):
        return json.dumps(re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value))[:limit]) if value else '-'

    def _log_state(self):
        """One line to the helper log when the recorder's state, reason or automatic result changes (never per tick).
        Counts only: no bodies, stand-ins, connect addresses or proxy details. Runs on the recorder's loop."""
        if not self.log: return
        with self.lock:
            state, recording = self.snapshot.get('state'), self.snapshot.get('recording')
            capture = self.snapshot.get('captureId') if recording else None
            adapt = dict(self.snapshot.get('adapt') or {})
        status, message = adapt.get('status'), adapt.get('message')
        signature = (state, self.follow_paused, self.follow_reason, capture, status, message)
        if signature == self.log_signature: return
        self.log_signature = signature
        record = self.browser.recording if self.browser else None
        entries = list(record['har']['log']['entries']) if record else []
        hosts = {urlsplit((e.get('request') or {}).get('url', '')).hostname for e in entries} - {None}
        line = (f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} recorder state={state or '-'} "
                f"paused={'yes' if self.follow_paused else 'no'} reason={self._log_text(self.follow_reason)} "
                f"capture={capture or '-'} entries={len(entries)} "
                f"bodies={sum(1 for e in entries if 'postData' in (e.get('request') or {}))} hosts={len(hosts)} "
                f"frames={len((record or {}).get('frames') or {})} pages={len((record or {}).get('pages') or {})} "
                f"result={status or '-'} message={self._log_text(message)}")
        try: self.log(line)
        except Exception: pass

    async def recorder(self):
        if self.browser is None and self.connect_file:
            self.browser = self.browser_factory('http://127.0.0.1:9222', self.directory, url_filter=self.url_filter,
                                                connect_file=self.connect_file)
        if self.browser is None:
            endpoint = self.endpoint
            if not endpoint and self.profile:
                try:
                    port = int((self.profile / 'DevToolsActivePort').read_text().splitlines()[0])
                    if not 1 <= port <= 65535: raise ValueError()
                except (OSError, ValueError, IndexError):
                    raise RecordingError('Relaunch this test browser with recording support. Its profile has no local debugging connection.') from None
                endpoint = f'http://127.0.0.1:{port}'
            self.browser = self.browser_factory(endpoint or 'http://127.0.0.1:9222', self.directory, url_filter=self.url_filter)
        return self.browser

    def tabs(self):
        async def read():
            browser = await self.recorder()
            return [{'tabId': row['tabId'], 'title': row['title'], 'url': display_address(row['url'])}
                    for row in await browser.tabs() if self.url_filter(row['url'])]
        pending = asyncio.run_coroutine_threadsafe(read(), self.loop)
        try:
            return pending.result(timeout=15)
        except Exception:
            pending.cancel()
            raise RecordingError('Cannot connect to the testing browser. Start it with local debugging enabled at the helper’s configured recording address.') from None

    def start(self, options):
        if not isinstance(options, dict) or set(options) - {'tabId', 'url', 'requestId', 'sessionId', 'environment'}:
            raise RecordingError('Choose a test tab and address.')
        rid, tab_id = options.get('requestId'), options.get('tabId')
        if not isinstance(rid, str) or not re.fullmatch(r'[a-f0-9-]{36}', rid):
            raise RecordingError('Refresh the panel before starting a test.')
        address = test_address(options['url']) if options.get('url') else ''
        if tab_id is not None and (not isinstance(tab_id, str) or not re.fullmatch(r'TAB[a-f0-9]{32}', tab_id)):
            raise RecordingError('Refresh the testing tabs.')
        if not tab_id and not address:
            raise RecordingError('Enter an address for the new test tab.')
        if self.auto_follow and not self.follow_paused:
            raise RecordingError('Every tab is being watched for checkouts. Pause watching to run a single-tab test.')
        with self.lock:
            if self.snapshot.get('requestId') == rid:
                return deepcopy(self.snapshot)
            if self.snapshot['state'] in ('starting', 'recording', 'stopping'):
                raise RecordingError('Stop and save the current test first.')
            self.auto_start = None
            self.snapshot = {'state': 'starting', 'recording': False, 'entries': 0, 'requestId': rid,
                             'url': display_address(address) if address else '', 'error': None,
                             'environment': options.get('environment')}
            result = deepcopy(self.snapshot)
            self.operation = asyncio.run_coroutine_threadsafe(self._start(tab_id, address, options), self.loop)
        return result

    async def _start(self, tab_id, address, options):
        try:
            browser = await self.recorder()
            await browser.connect()
            if tab_id:
                await browser.select(tab_id)
                if not self.url_filter(browser.page().url):
                    raise RecordingError('Choose a merchant tab. Tokenization and local helper traffic are excluded.')
            else:
                if len(browser.browser.contexts) != 1:
                    raise RecordingError('Choose an existing tab when multiple browser contexts are open.')
                page = await browser.browser.contexts[0].new_page()
                tab_id = 'TAB' + uuid.uuid4().hex
                browser.pages[tab_id], browser.selected = page, tab_id
            # Install request/frame listeners and persist the first checkpoint BEFORE navigation.
            capture = await browser.start()
            capture_meta = browser.recording['har']['log']['_capture']
            capture_meta['testUrl'] = address or browser.page(allow_blank=True).url
            capture_meta['testContext'] = {key: options.get(key) for key in ('sessionId', 'environment')}
            self.update(state='recording', recording=True, captureId=capture['captureId'],
                        url=display_address(address or browser.page(allow_blank=True).url), error=None)
            if self.adapt:
                self.adapt_run = {'captureId': capture['captureId'], 'environment': options.get('environment'),
                                  'checked': 0, 'task': None, 'terminal': False, 'nextAt': 0,
                                  'delay': self.adapt_interval}
            self.monitor = asyncio.create_task(self._monitor(browser.recording))
            if address:
                try:
                    await browser.page(allow_blank=True).goto(address, wait_until='domcontentloaded', timeout=30000)
                except Exception:
                    self.update(error='The page did not finish loading. Recording is still active; the failed navigation is included.')
        except Exception as error:
            if self.browser and self.browser.recording:
                await self._stop('start-failed')
            self.update(state='failed', recording=False, error=str(error) if isinstance(error, RecordingError) else
                        'Recording could not start. Check the local debugging address and install the helper’s recording dependency. No test navigation was started.')

    async def _monitor(self, record):
        while self.browser and self.browser.recording is record:
            await asyncio.sleep(1)
            if self.browser.recording is not record:
                break
            meta = record['har']['log']['_capture']
            if record.get('follow') and not self.browser.browser.is_connected():
                self._spawn(self._rollover(record, 'browser-disconnected'))
                break
            if meta.get('tabClosed') or not self.browser.browser.is_connected():
                await self._stop('tab-closed' if meta.get('tabClosed') else 'browser-disconnected')
                break
            self.update(entries=len(record['har']['log']['entries']), omittedRequests=meta['omittedRequests'],
                        excludedRequests=meta['excludedRequests'], bodyErrors=meta['bodyErrors'],
                        checkpointError=bool(meta.get('checkpointError')),
                        # Follow mode: how many web pages are attached (0: nothing to watch yet).
                        **({'pages': len(record.get('pages') or {})} if record.get('follow') else {}))
            try:
                self._live_adapt(record)
            except Exception:
                pass  # Automatic adaptation never fails or stops a recording.
            self._log_state()
            if record.get('follow'):
                reason = self._rollover_due(record)
                if reason:
                    self._spawn(self._rollover(record, reason))
                    break

    # ------------------------------------------------------------ follow mode

    FOLLOW_CAP = 0.9  # Fraction of the entry or body limit at which a follow capture rolls over.

    def follow(self, options):
        """The panel reports the selected session: {'sessionId', 'environment', 'card'}. Returns promptly."""
        if not self.auto_follow:
            raise RecordingError('Follow mode is off in this helper. Start the kit with ./awg start (without --no-adapt or --review).')
        if not isinstance(options, dict) or set(options) - {'sessionId', 'environment', 'card'}:
            raise RecordingError('Invalid follow request.')
        sid = options.get('sessionId')
        if sid is not None and (not isinstance(sid, str) or not re.fullmatch(r'RS[A-Za-z0-9]+', sid)):
            raise RecordingError('Invalid session.')
        self.follow_target = {'sessionId': sid, 'environment': options.get('environment'), 'card': options.get('card') is True}
        self._schedule_follow()
        return self.status()

    def pause(self, paused, wait=20):
        """Pause or resume follow mode. Paused stays paused across rollovers until resumed. A pause has taken effect
        (the capture has ended) when this answers, within `wait` seconds."""
        if not self.auto_follow:
            raise RecordingError('Follow mode is off in this helper. Start the kit with ./awg start (without --no-adapt or --review).')
        if not isinstance(paused, bool):
            raise RecordingError('Invalid pause request.')
        if not paused and self.snapshot.get('recording') and not self.snapshot.get('follow'):
            raise RecordingError('Stop and save the single-tab test before resuming watching.')
        self.follow_paused = paused
        deadline = time.monotonic() + wait
        pending = self.follow_future
        if pending and not pending.done():  # Let a sync already running finish, then apply the pause.
            try: pending.result(timeout=max(0, deadline - time.monotonic()))
            except Exception: pass
        self.follow_future = None
        future = self._schedule_follow()
        if paused and future:
            try: future.result(timeout=max(0, deadline - time.monotonic()))
            except Exception: pass
        return self.status()

    def _schedule_follow(self):
        """At most one follow sync in flight: ticks arriving while one runs (or waits on the browser) add none."""
        if self.closing: return None
        if self.follow_future and not self.follow_future.done():
            return self.follow_future
        self.follow_future = asyncio.run_coroutine_threadsafe(self._follow_sync(), self.loop)
        return self.follow_future

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.adapt_tasks.add(task)
        task.add_done_callback(self.adapt_tasks.discard)
        return task

    async def _follow_sync(self):
        async with self.follow_lock:
            await self._follow_sync_locked()
        self._log_state()

    async def _follow_sync_locked(self):
        """Make the running capture match the panel: one follow capture for the selected card session, or none."""
        if self.closing: return
        target = self.follow_target or {}
        record = self.browser.recording if self.browser else None
        if not target.get('sessionId'):
            self.follow_reason = 'Waiting for the panel to report the selected session.'
        elif not target.get('card'):
            self.follow_reason = 'Select a session with a card: the selected session has no card stand-in to look for.'
        want = not self.follow_paused and target.get('sessionId') and target.get('card')
        if record and record.get('follow'):
            context = record['har']['log']['_capture'].get('testContext') or {}
            if want and context.get('sessionId') == target['sessionId'] and context.get('environment') == target.get('environment'):
                return
            # Pausing ends at once, without a last automatic check (nothing is deployed because of a pause).
            await self._finish_follow(record, 'paused' if self.follow_paused else 'session-changed',
                                      judge=not self.follow_paused)
            record = None
        if want and not record and self.snapshot['state'] not in ('starting', 'stopping'):
            if self._attach_backing_off():
                return  # A cloud browser that refused the last attach: wait before asking again.
            await self._start_follow(target)

    ATTACH_BACKOFF_MAX = 60

    def _connect_identity(self):
        """Modification time and size of the connect file: tells a rewritten file apart without reading the address."""
        try:
            stat = self.connect_file.stat()
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def _attach_backing_off(self):
        """Connect-file mode: True while the next attach is not due yet. A rewritten file is tried at once."""
        if not self.connect_file:
            return False
        identity = self._connect_identity()
        backoff = self.attach_backoff
        if identity != backoff['identity']:
            backoff.update(delay=0, nextAt=0, identity=identity)
            return False
        return self.loop.time() < backoff['nextAt']

    def _attach_result(self, ok):
        """After an attach in connect-file mode: reset on success, else wait 2, 4, 8 … ATTACH_BACKOFF_MAX seconds."""
        if not self.connect_file:
            return
        backoff = self.attach_backoff
        if ok:
            backoff.update(delay=0, nextAt=0)
            return
        backoff['delay'] = min(backoff['delay'] * 2, self.ATTACH_BACKOFF_MAX) if backoff['delay'] else 2
        backoff['nextAt'] = self.loop.time() + backoff['delay']
        backoff['identity'] = self._connect_identity()

    async def _start_follow(self, target):
        try:
            browser = await self.recorder()
            await browser.connect()
            # In memory only: a capture is written when it turns out to hold card traffic. Frames seen by the capture
            # just discarded for the same session carry over, so a card frame loaded before the rollover stays known.
            seed = self.follow_seed if (self.follow_seed or {}).get('sessionId') == target['sessionId'] else None
            self.follow_seed = None
            capture = await browser.start(follow=True, persist=False, **({'frames': seed['frames']} if seed else {}))
            if self.closing:  # The helper began shutting down while this capture started: end it unwritten.
                await browser.stop('helper-stopped', save=False)
                return
            meta = browser.recording['har']['log']['_capture']
            meta['testUrl'] = ''
            meta['testContext'] = {'sessionId': target['sessionId'], 'environment': target.get('environment')}
            with self.lock:
                kept = {key: self.snapshot[key] for key in ('lastAdapt', 'lastSaved') if key in self.snapshot}
                self.snapshot = {'state': 'recording', 'recording': True, 'follow': True, 'entries': 0, 'url': '',
                                 'captureId': capture['captureId'], 'error': None,
                                 'environment': target.get('environment'), **kept}
            self.adapt_run = {'captureId': capture['captureId'], 'environment': target.get('environment'),
                              'checked': 0, 'task': None, 'terminal': False, 'nextAt': 0,
                              'delay': self.adapt_interval, 'startedAt': self.loop.time(),
                              'follow': True, 'sessionId': target['sessionId']}
            self._attach_result(True)
            self.follow_reason = None
            self.monitor = asyncio.create_task(self._monitor(browser.recording))
        except Exception as error:
            if self.browser and self.browser.recording:
                try: await self.browser.stop('start-failed', save=False)
                except Exception: pass
            # BrowserNotReady messages are fixed text (never the connect address); anything else gets a fixed one.
            self._attach_result(False)
            self.follow_reason = (str(error) if isinstance(error, BrowserNotReady)
                                  else 'The testing browser is not reachable yet. Watching starts when it is.')

    def _uncovered(self, record):
        """Finished request bodies that no live check has seen yet."""
        run = self.adapt_run
        finished = [e for e in record['har']['log']['entries'] if e.get('_state') == 'finished']
        return sum(1 for e in finished if 'postData' in e.get('request', {})) - (run['checked'] if run else 0)

    def _rollover_due(self, record):
        """Why the running follow capture should end now, or None."""
        run = self.adapt_run
        if not run or run['captureId'] != record['id']:
            return None
        meta = record['har']['log']['_capture']
        entries = len(record['har']['log']['entries'])
        request_used = meta.get('capturedRequestBodyBytes', 0) / max(1, meta.get('maxRequestBodyBytes', 1) or 1)
        # Past the hard limit nothing waits: no running check and no unjudged bodies defer the rollover any more.
        # _finish_follow then judges what is left and decides whether to keep the capture.
        hard = (meta.get('omittedRequests') or entries >= meta['maxEntries'] or request_used >= 1
                or meta['capturedBodyBytes'] >= meta['maxTotalBodyBytes'])
        if hard and not run['terminal']:
            return 'limit-waiting' if run.get('last') == 'waiting' else 'limit-hard'
        if run['task'] and not run['task'].done():
            return None
        if run['terminal']:
            return 'finished'
        at_cap = (entries >= self.FOLLOW_CAP * meta['maxEntries'] or request_used >= self.FOLLOW_CAP
                  or meta['capturedBodyBytes'] >= self.FOLLOW_CAP * meta['maxTotalBodyBytes'])
        too_old = self.loop.time() - run['startedAt'] >= self.follow_max_age
        if run.get('last') == 'waiting':
            return 'limit-waiting' if at_cap else None  # Partial card evidence: keep going until the cap.
        if not (at_cap or too_old):
            return None
        if self._uncovered(record) > 0:
            run['nextAt'] = 0  # Judge the newest bodies before deciding to discard.
            return None
        return 'limit'

    async def _rollover(self, record, reason):
        async with self.follow_lock:
            if not self.browser or self.browser.recording is not record:
                return
            await self._finish_follow(record, reason)
            await self._follow_sync_locked()
        self._log_state()

    async def _finish_follow(self, record, reason, judge=True):
        """End a follow capture. It is saved only when it held card traffic; otherwise nothing is written."""
        run = self.adapt_run if self.adapt_run and self.adapt_run['captureId'] == record['id'] else None
        if run and not judge and run['task'] and not run['task'].done():
            # Pause or shutdown: ask the running check to stop before its next write, and wait a bounded time for it.
            if run.get('cancel'): run['cancel'].set()
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.gather(run['task'], return_exceptions=True)), timeout=15)
            except Exception:
                pass
        if run and not run['terminal'] and judge:
            if run['task'] and not run['task'].done():
                await asyncio.gather(run['task'], return_exceptions=True)
            if self.browser.browser.is_connected() and self._uncovered(record) > 0 and not run['terminal']:
                run['nextAt'] = 0
                self._live_adapt(record)  # One last look at bodies that arrived after the previous check.
                if run['task']: await asyncio.gather(run['task'], return_exceptions=True)
        keep = bool(run and (run['terminal'] or run.get('last') == 'waiting'))
        result = None
        try:
            result = await self.browser.stop(reason, save=keep)
        except Exception:
            result = None
        finally:
            # Relaunch mode: the capture of the adapted checkout is on disk (or its save failed): now the launcher
            # may restart the browser.
            if run and run.get('announce'):
                self._announce(run)
        if not keep and record.get('follow') and reason.startswith('limit'):
            # Discarded at a limit: the next capture of the same session starts with the frames seen so far.
            context = record['har']['log']['_capture'].get('testContext') or {}
            self.follow_seed = {'sessionId': context.get('sessionId'), 'frames': getattr(self.browser, 'last_frames', [])}
        with self.lock:
            self.snapshot.update(state='idle', recording=False, follow=False)
            if keep and result:
                self.snapshot['lastSaved'] = {'captureId': result['captureId'], 'path': result.get('path')}
        if keep and judge and run and not run['terminal'] and self.adapt:
            self._spawn(self._adapt_saved(run))  # Partial evidence: decide on the finished capture.

    ANNOUNCE_DEADLINE = 30  # Seconds: the latest a relaunch-mode result is announced if the save never finishes.

    def _announce(self, run, result=None):
        """Call on_terminal once per run. A failing hook never affects the recording."""
        result = result or run.get('announce')
        if not result or run.get('announced') or not self.on_terminal:
            return
        run['announced'] = True
        timer = run.get('announceTimer')
        if timer and timer is not asyncio.current_task() and not timer.done():
            timer.cancel()
        try: self.on_terminal(result, run)
        except Exception: pass

    async def _announce_later(self, run):
        """The bound for relaunch mode: announce even if stopping the capture hangs."""
        await asyncio.sleep(self.ANNOUNCE_DEADLINE)
        self._announce(run)

    # Results after which a recording is not offered to automatic adaptation again.
    ADAPT_TERMINAL = ('adapted', 'deployed-no-session', 'needs-function', 'needs-review', 'deploy-stopped',
                      'unchanged', 'unconfirmed')
    # Non-final results while recording: the next check waits longer each time (adapt_interval, doubling, capped).
    ADAPT_PENDING = ('no-card-traffic', 'waiting')

    def _live_adapt(self, record):
        """Hand a snapshot of the finished requests to the adapt callable when new request bodies have arrived.
        Cheap when nothing changed; never overlaps; runs the callable off the event loop."""
        run = self.adapt_run
        if not self.adapt or not run or run['terminal'] or (run['task'] and not run['task'].done()):
            return
        if self.loop.time() < run['nextAt']: return
        log = record['har']['log']
        finished = [e for e in log['entries'] if e.get('_state') == 'finished']
        with_bodies = sum(1 for e in finished if 'postData' in e.get('request', {}))
        if with_bodies <= run['checked']: return
        run['checked'] = with_bodies
        snapshot = {key: deepcopy(value) for key, value in log.items() if key != 'entries'}
        snapshot['entries'] = deepcopy(finished)
        run['task'] = asyncio.create_task(self._adapt_live(run, snapshot))
        self.adapt_tasks.add(run['task'])
        run['task'].add_done_callback(self.adapt_tasks.discard)

    async def _adapt_live(self, run, snapshot):
        # The frame inventory is stored only at stop. Take a fresh one for this copy, never the live record, so the
        # workflow can require that the card request came from a frame with card fields.
        try:
            frames = await asyncio.wait_for(self.browser.frames(), timeout=10)
            snapshot.setdefault('_capture', {})['frames'] = frames
        except Exception:
            pass  # Best effort: without an inventory the profile reports frame fields as unknown.
        return await self._adapt(run, snapshot)

    async def _call_adapt(self, *args, **kwargs):
        """Run the adapt callable in its own daemon thread, so helper shutdown never waits on it."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def work():
            try:
                value, failed = self.adapt(*args, **kwargs), False
            except BaseException as error:
                value, failed = error, True
            def deliver():
                if not future.done():
                    (future.set_exception if failed else future.set_result)(value)
            try:
                loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                pass  # The loop has closed: the helper is shutting down.
            finally:
                self.adapt_threads.discard(threading.current_thread())

        thread = threading.Thread(target=work, daemon=True, name='awg-auto-adapt')
        self.adapt_threads.add(thread)
        thread.start()
        return await future

    async def _adapt(self, run, log=None):
        try:
            # One Event per call: setting it stops this check before its next write (a pause), nothing else.
            run['cancel'] = threading.Event()
            extra = {'cancel': run['cancel']} if self.adapt_cancellable else {}
            result = await self._call_adapt(run['captureId'], log=log, environment=run['environment'], **extra)
            if not isinstance(result, dict): raise TypeError()
        except ValueError as error:
            # The workflow's ValueError messages are written to be shown (for example: Sandbox only).
            result = {'status': 'failed', 'message': str(error)[:300] or 'Automatic adaptation could not complete.'}
        except Exception:
            result = {'status': 'failed', 'message': 'Automatic adaptation could not complete. The recording is unaffected; '
                      'use Adapt to this checkout after saving, or the assistant connected over MCP.'}
        if result.get('status') in self.ADAPT_TERMINAL:
            first = not run['terminal']
            run['terminal'] = True
            if first and self.on_terminal:
                if self.relaunch and run.get('follow'):
                    # The launcher restarts the cloud browser as soon as it hears of the result: tell it only after
                    # the capture is saved (_finish_follow), or at the latest ANNOUNCE_DEADLINE seconds from now.
                    run['announce'] = result
                    run['announceTimer'] = self._spawn(self._announce_later(run))
                else:
                    self._announce(run, result)
        run['last'] = result.get('status')
        run['last'] = result.get('status')
        if log is not None:
            run['nextAt'] = self.loop.time() + run['delay']
            if result.get('status') in self.ADAPT_PENDING:
                run['delay'] = min(run['delay'] * 2, self.adapt_max_interval)
        with self.lock:
            if result.get('status') in self.ADAPT_TERMINAL:
                # Kept across follow-mode rollovers: the last final result stays visible in the Recording view.
                self.snapshot['lastAdapt'] = {**result, 'captureId': run['captureId']}
            if self.snapshot.get('captureId') == run['captureId']:
                # A live check that sees no card traffic yet, or is waiting for the rest of the card, does not
                # replace an earlier, more useful result.
                previous = self.snapshot.get('adapt') or {}
                pending = self.ADAPT_PENDING
                if not (log is not None and result.get('status') in pending and previous.get('status') not in (None, 'checking', *pending)):
                    self.snapshot['adapt'] = result
        self._log_state()
        return result

    def stop(self):
        with self.lock:
            state = self.snapshot['state']
            if state == 'starting':
                raise RecordingError('Wait for recording to start before stopping it.')
            if state != 'recording':
                return deepcopy(self.snapshot)
            if self.snapshot.get('follow'):
                raise RecordingError('Every tab is being watched for checkouts. Use Pause watching to stop.')
            self.snapshot['state'] = 'stopping'
            if self.operation and not self.operation.done():
                self.operation.cancel()
            self.operation = asyncio.run_coroutine_threadsafe(self._stop('stopped'), self.loop)
            return deepcopy(self.snapshot)

    async def _stop(self, reason):
        async with self.stop_lock:
            await self._save(reason)

    async def _save(self, reason):
        if self.browser and self.browser.recording and self.browser.recording.get('follow'):
            # Helper shutdown: keep a follow capture only if it held card traffic; no last check, nothing deployed.
            await self._finish_follow(self.browser.recording, reason, judge=False)
            return
        try:
            if self.browser and self.browser.recording:
                result = await self.browser.stop(reason)
                self.update(state='saved', recording=False, **{key: result[key] for key in
                    ('captureId', 'path', 'entries', 'incompleteEntries', 'omittedRequests', 'bodyErrors', 'excludedRequests')},
                    stoppedReason=reason)
                if self.repair and reason != 'helper-stopped':
                    self.update(repair={'status': 'checking', 'message': 'Checking the captured failure against DEV configuration…'})
                    task = asyncio.create_task(self._repair(result['captureId']))
                    self.repair_tasks.add(task)
                    task.add_done_callback(self.repair_tasks.discard)
                run = self.adapt_run
                if self.adapt and run and run['captureId'] == result['captureId'] and reason != 'helper-stopped':
                    task = asyncio.create_task(self._adapt_saved(run))
                    self.adapt_tasks.add(task)
                    task.add_done_callback(self.adapt_tasks.discard)
        except Exception:
            self.update(state='failed', recording=False,
                        error='Final HAR save failed. The last local checkpoint may be incomplete; check the capture folder.')

    async def _adapt_saved(self, run):
        """After a save, adapt the whole HAR unless a live check already reached a final result."""
        if run['task'] and not run['task'].done():
            await asyncio.gather(run['task'], return_exceptions=True)
        if run['terminal']: return
        with self.lock:
            if self.snapshot.get('captureId') == run['captureId']:
                self.snapshot['adapt'] = {'status': 'checking', 'message': 'Checking the saved recording for card traffic…'}
        run['task'] = asyncio.current_task()
        await self._adapt(run)

    async def _repair(self, capture_id):
        try:
            result = await asyncio.to_thread(self.repair, capture_id)
        except Exception:
            result = {'status': 'needs-review', 'message': 'HAR saved. Repair could not complete; inspect DEV connectivity and the private repair journal.'}
        with self.lock:
            if self.snapshot.get('captureId') == capture_id:
                self.snapshot['repair'] = result

    def close(self, adapt_wait=5):
        # No new follow capture starts from here on (a sync already inside a start ends its capture unwritten).
        self.closing = True
        # Ask a running automatic adaptation to stop between steps, give it a short bounded time, then shut down
        # regardless. Its thread is a daemon and never keeps the helper alive.
        if self.adapt_threads and self.adapt_cancel:
            try:
                self.adapt_cancel()
            except Exception:
                pass
        deadline = time.monotonic() + adapt_wait
        for thread in list(self.adapt_threads):
            thread.join(timeout=max(0, deadline - time.monotonic()))

        async def finish():
            for task in list(self.adapt_tasks):
                task.cancel()
            if self.adapt_tasks:
                await asyncio.gather(*self.adapt_tasks, return_exceptions=True)
            if self.monitor:
                self.monitor.cancel()
                await asyncio.gather(self.monitor, return_exceptions=True)
            if self.operation and not self.operation.done():
                self.operation.cancel()
            await self._stop('helper-stopped')
            if self.repair_tasks:
                await asyncio.gather(*self.repair_tasks, return_exceptions=True)
            if self.browser:
                await self.browser.close()
            pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in pending: task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            asyncio.run_coroutine_threadsafe(finish(), self.loop).result(timeout=20)
        except Exception:
            pass  # Shutdown continues; a stuck step must not keep the helper running.
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            if not self.thread.is_alive(): self.loop.close()
