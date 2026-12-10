"""Recording lifecycle checks with synthetic traffic; no merchant or account access."""
import asyncio
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import uuid

from panel_recording import TestRecording, RecordingError, test_address


class FakeCapture:
    def __init__(self, endpoint, directory, **kwargs):
        self.recording = None
        self.pages = {}
        self.selected = None
        self.order = []
        self.directory = Path(directory)
        self.browser = SimpleNamespace(contexts=[SimpleNamespace(new_page=self.new_page)], is_connected=lambda: True)

    async def connect(self): pass
    async def new_page(self):
        self.page_object = SimpleNamespace(url='about:blank', goto=self.navigate)
        return self.page_object
    def page(self, **kwargs): return self.page_object
    async def start(self):
        self.order.append('capture')
        self.recording = {'har': {'log': {'entries': [], '_capture': {'omittedRequests':0, 'excludedRequests':0, 'bodyErrors':0}}}}
        return {'captureId':'CAP' + 'a' * 32}
    async def navigate(self, url, **kwargs):
        self.order.append('navigate')
        if url.endswith('/failure'): raise OSError('PRIVATE URL AND SECRET')
        self.page_object.url = url
    async def stop(self, reason):
        self.recording = None
        return {'captureId':'CAP' + 'a'*32, 'path':str(self.directory/'fixture.har'), 'entries':4,
                'incompleteEntries':0, 'omittedRequests':0, 'excludedRequests':2, 'bodyErrors':0}
    async def close(self): pass


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FakeCapture)
    def tearDown(self):
        self.rec.close()
        self.temp.cleanup()
    def options(self, url='https://merchant.invalid/start'):
        return {'requestId':str(uuid.uuid4()), 'url':url, 'sessionId':'RSFIXTURE', 'environment':'dev'}
    def wait(self, state):
        for _ in range(100):
            value = self.rec.status()
            if value['state'] == state: return value
            time.sleep(.01)
        self.fail('Expected state '+state)
    def test_recording_precedes_navigation_and_duplicate_start_never_navigates_twice(self):
        options = self.options()
        self.rec.start(options)
        self.wait('recording')
        self.rec.start(options)
        with self.assertRaises(RecordingError): self.rec.start(self.options())
        self.assertEqual(self.rec.browser.order, ['capture','navigate'])
        self.rec.stop()
        self.assertEqual(self.wait('saved')['entries'], 4)
        self.assertFalse(self.rec.status()['recording'])
    def test_failed_navigation_keeps_recording_without_private_error(self):
        self.rec.start(self.options('https://merchant.invalid/failure'))
        result = self.wait('recording')
        self.assertIn('still active', result['error'])
        self.assertNotIn('SECRET', json.dumps(result))
        self.rec.stop(); self.wait('saved')
    def test_capture_failure_does_not_navigate(self):
        class Broken(FakeCapture):
            async def start(self): raise OSError('SECRET')
        self.rec.browser_factory = Broken
        self.rec.start(self.options())
        result = self.wait('failed')
        self.assertEqual(self.rec.browser.order, [])
        self.assertNotIn('SECRET', json.dumps(result))
    def test_closing_selected_tab_automatically_saves(self):
        self.rec.start(self.options()); self.wait('recording')
        self.rec.browser.recording['har']['log']['_capture']['tabClosed'] = True
        for _ in range(150):
            if self.rec.status()['state'] == 'saved': break
            time.sleep(.01)
        self.assertEqual(self.rec.status()['stoppedReason'], 'tab-closed')
    def test_rejects_internal_and_tokenization_targets(self):
        for value in ('file:///private/card', 'https://user:password@merchant.invalid/',
                      'http://127.0.0.1:9222', 'https://sandbox.vgsapi.io/cards',
                      'https://tenant.sandbox.verygoodproxy.io/cards', 'https://tenant.verygoodproxy.com/aliases',
                      'https://js.verygoodvault.com/', 'https://vault.sandbox.vault-api.verygoodvault.com/cards'):
            with self.assertRaises(RecordingError): self.rec.start(self.options(value))
        self.assertEqual(self.rec.status()['state'], 'idle')

    def test_missing_profile_connection_is_explicit_and_does_not_open_a_tab(self):
        self.rec.endpoint = None
        self.rec.profile = Path(self.temp.name)
        self.assertIn('Relaunch', self.rec.status()['setupRequired'])
        self.rec.start(self.options())
        self.assertIn('Relaunch', self.wait('failed')['error'])
        self.assertIsNone(self.rec.browser)

    def test_saved_capture_runs_repair_and_keeps_har_when_repair_fails(self):
        calls = []
        def repair(cid):
            calls.append(cid)
            raise RuntimeError('SECRET')
        self.rec.repair = repair
        self.rec.start(self.options()); self.wait('recording')
        self.rec.stop(); self.wait('saved')
        for _ in range(100):
            if self.rec.status().get('repair', {}).get('status') == 'needs-review': break
            time.sleep(.01)
        state = self.rec.status()
        self.assertEqual(calls, [state['captureId']])
        self.assertEqual(state['state'], 'saved')
        self.assertEqual(state['repair']['status'], 'needs-review')
        self.assertNotIn('SECRET', json.dumps(state))


class AutomaticAdaptTests(unittest.TestCase):
    """The recorder's automatic-adaptation hooks with a fake adapt callable; no account or merchant access."""
    CID = 'CAP' + 'a' * 32

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.calls, self.results = [], []
        def adapt(capture_id, log=None, environment=None):
            self.calls.append({'captureId': capture_id, 'live': log is not None, 'environment': environment,
                               'entries': None if log is None else len(log['entries'])})
            self.frames = None if log is None else log['_capture'].get('frames')
            result = self.results.pop(0) if self.results else {'status': 'no-card-traffic'}
            if isinstance(result, Exception): raise result
            return result
        self.rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FakeCapture, adapt=adapt,
                                 adapt_interval=0, auto_start='https://merchant.invalid/checkout?cart=PRIVATE')
    def tearDown(self):
        self.rec.close()
        self.temp.cleanup()
    def start(self):
        self.rec.start({'requestId': str(uuid.uuid4()), 'url': 'https://merchant.invalid/start', 'sessionId': 'RSFIXTURE',
                        'environment': 'sandbox'})
        for _ in range(100):
            if self.rec.status()['state'] == 'recording': return
            time.sleep(.01)
        self.fail('recording did not start')
    def add(self, body=True, state='finished'):
        request = {'method': 'POST', 'url': 'https://pay.invalid/charge'}
        if body: request['postData'] = {'mimeType': 'application/json', 'text': '{"pan":"fixture"}'}
        self.rec.browser.recording['har']['log']['entries'].append({'request': request, '_state': state})
    def until(self, predicate, seconds=6):
        end = time.time() + seconds
        while time.time() < end:
            if predicate(): return True
            time.sleep(.05)
        return False

    def test_status_reports_automatic_mode_and_offers_launch_address_once(self):
        status = self.rec.status()
        self.assertTrue(status['autoAdapt'])
        self.assertEqual(status['autoStart'], {'url': 'https://merchant.invalid/checkout'})
        self.start()
        self.assertNotIn('autoStart', self.rec.status())
        self.assertEqual(self.rec.status()['environment'], 'sandbox')

    def test_live_trigger_runs_on_new_card_bodies_and_stops_after_a_final_result(self):
        self.results = [{'status': 'no-card-traffic'}, {'status': 'adapted', 'session': {'id': 'RSNEW', 'allowedHosts': ['pay.invalid']}}]
        self.start()
        time.sleep(1.5)
        self.assertEqual(self.calls, [], 'no request bodies yet, so nothing is checked')
        self.add(body=False); self.add(state='pending')
        time.sleep(1.5)
        self.assertEqual(self.calls, [])
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 1))
        self.assertEqual(self.calls[0], {'captureId': self.CID, 'live': True, 'environment': 'sandbox', 'entries': 2})
        self.add()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'adapted'))
        self.add(); self.add()
        time.sleep(1.5)
        self.assertEqual(len(self.calls), 2, 'a final result stops the live trigger')
        self.assertEqual(self.rec.status()['state'], 'recording')
        self.rec.stop()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'saved'))
        time.sleep(.3)
        self.assertEqual(len(self.calls), 2, 'the save does not adapt again after a final result')
        self.assertEqual(self.rec.status()['adapt']['status'], 'adapted')

    def test_saved_recording_is_adapted_and_failures_never_stop_recording(self):
        self.results = [RuntimeError('SECRET'), {'status': 'needs-function', 'unresolved': ['Write the encrypt function.']}]
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'failed'))
        self.assertEqual(self.rec.status()['state'], 'recording')
        self.assertNotIn('SECRET', json.dumps(self.rec.status()))
        self.rec.stop()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'needs-function'))
        self.assertEqual(self.calls[-1], {'captureId': self.CID, 'live': False, 'environment': 'sandbox', 'entries': None})
        self.assertEqual(self.rec.status()['state'], 'saved')

    def test_live_snapshot_gets_a_fresh_frame_inventory_on_the_copy_only(self):
        class Framed(FakeCapture):
            async def frames(self):
                return [{'url': 'https://pay.invalid/frame', 'origin': 'https://pay.invalid', 'inputs': [{'tag': 'input', 'name': 'cardnumber'}]}]
        self.rec.browser_factory = Framed
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 1))
        self.assertEqual(self.frames[0]['origin'], 'https://pay.invalid')
        self.assertNotIn('frames', self.rec.browser.recording['har']['log']['_capture'], 'the live record is not changed')

    def test_live_snapshot_without_frame_support_is_still_adapted(self):
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 1))
        self.assertIsNone(self.frames)

    def test_live_checks_back_off_while_nothing_is_decided(self):
        self.rec.adapt_interval, self.rec.adapt_max_interval = 0.01, 0.04
        self.results = [{'status': 'no-card-traffic'}, {'status': 'waiting'}, {'status': 'waiting'}, {'status': 'waiting'}]
        self.start()
        delays = []
        for count in range(1, 5):
            self.add()
            self.assertTrue(self.until(lambda: len(self.calls) == count))
            self.assertTrue(self.until(lambda: self.rec.adapt_run['task'].done()))
            delays.append(self.rec.adapt_run['delay'])
        self.assertEqual(delays, [0.02, 0.04, 0.04, 0.04])

    def test_needs_review_and_deploy_stopped_are_final(self):
        for status in ('needs-review', 'deploy-stopped'):
            self.calls.clear()
            self.results = [{'status': status, 'message': 'Nothing was deployed.'}]
            self.start()
            self.add()
            self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == status))
            self.add(); self.add()
            time.sleep(1.5)
            self.rec.stop()
            self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'saved'))
            time.sleep(.3)
            self.assertEqual(len(self.calls), 1, status)

    def test_close_does_not_wait_for_a_stuck_adaptation(self):
        import threading
        release, cancelled = threading.Event(), []
        def stuck(capture_id, log=None, environment=None):
            self.calls.append(capture_id)
            release.wait(30)
            return {'status': 'adapted'}
        self.rec.adapt = stuck
        self.rec.adapt_cancel = lambda: cancelled.append(True)
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 1))
        started = time.monotonic()
        self.rec.close(adapt_wait=0.5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(cancelled, [True])
        self.assertTrue(all(t.daemon for t in self.rec.adapt_threads))
        release.set()
        self.rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FakeCapture)  # for tearDown

    def test_waiting_retries_on_new_bodies_and_the_save_still_adapts(self):
        waiting = {'status': 'waiting', 'message': 'Card number seen; waiting for the security code before adapting.'}
        self.results = [waiting, {'status': 'no-card-traffic'}, dict(waiting), {'status': 'adapted', 'session': {'id': 'RSNEW'}}]
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'waiting'))
        self.assertEqual(self.rec.status()['adapt']['message'], waiting['message'])
        time.sleep(1.5)
        self.assertEqual(len(self.calls), 1, 'no new bodies, no new check')
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 2))
        self.add()
        self.assertTrue(self.until(lambda: len(self.calls) == 3))
        self.rec.stop()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'adapted'))
        self.assertEqual(self.calls[-1]['live'], False, 'waiting is not final: the saved recording is adapted')

    def test_deployed_without_session_is_final(self):
        self.results = [{'status': 'deployed-no-session', 'adapter': {'id': 'ADfixture', 'name': 'shop'}, 'session': None}]
        self.start()
        self.add()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'deployed-no-session'))
        self.add(); self.add()
        time.sleep(1.5)
        self.rec.stop()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'saved'))
        time.sleep(.3)
        self.assertEqual(len(self.calls), 1, 'never adapted again after a deployment')
        self.assertEqual(self.rec.status()['adapt']['status'], 'deployed-no-session')

    def test_nothing_runs_without_the_adapt_callable(self):
        rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FakeCapture,
                            auto_start='https://merchant.invalid/checkout')
        try:
            status = rec.status()
            self.assertNotIn('autoAdapt', status)
            self.assertNotIn('autoStart', status)
            rec.start({'requestId': str(uuid.uuid4()), 'url': 'https://merchant.invalid/start'})
            self.assertTrue(self.until(lambda: rec.status()['state'] == 'recording'))
            rec.browser.recording['har']['log']['entries'].append({'request': {'postData': {'text': 'x'}}, '_state': 'finished'})
            time.sleep(1.5)
            rec.stop()
            self.assertTrue(self.until(lambda: rec.status()['state'] == 'saved'))
            self.assertNotIn('adapt', rec.status())
            self.assertIsNone(rec.adapt_run)
        finally: rec.close()
        self.assertEqual(self.calls, [])


class FrameUnionTests(unittest.TestCase):
    """The cumulative frame inventory a recording keeps (mcp_capture.merge_frames)."""
    def test_union_keeps_card_fields_after_the_page_moves_on_and_survives_failed_reads(self):
        from mcp_capture import merge_frames, MAX_UNION_FRAMES as MAX_FRAMES, MAX_FRAME_INPUTS
        card = {'tag': 'input', 'name': 'cardnumber', 'autocomplete': 'cc-number'}
        union = merge_frames({}, [
            {'url': 'https://shop.invalid/checkout', 'origin': 'https://shop.invalid', 'parentUrl': None, 'inputs': []},
            {'url': 'https://pay.invalid/card', 'origin': 'https://pay.invalid', 'parentUrl': 'https://shop.invalid/checkout',
             'inputs': [card]}])
        # The checkout navigates away: the card frame is gone from the next read, and another frame cannot be read.
        merge_frames(union, [{'url': 'https://shop.invalid/thanks', 'origin': 'https://shop.invalid', 'parentUrl': None, 'inputs': []},
                             {'url': 'https://shop.invalid/checkout', 'error': True, 'inputs': []}])
        self.assertEqual(union['https://pay.invalid/card']['inputs'], [card])
        self.assertEqual(union['https://pay.invalid/card']['parentUrl'], 'https://shop.invalid/checkout')
        self.assertNotIn('error', union['https://shop.invalid/checkout'])
        self.assertIn('https://shop.invalid/thanks', union)
        # Inputs are unioned without duplicates; a frame that once had card fields keeps them.
        cvc = {'tag': 'input', 'name': 'cvc'}
        merge_frames(union, [{'url': 'https://pay.invalid/card', 'inputs': [cvc, card]}, {'url': 'https://pay.invalid/card', 'inputs': []}])
        self.assertEqual(union['https://pay.invalid/card']['inputs'], [card, cvc])
        # Caps hold.
        merge_frames(union, [{'url': f'https://f{i}.invalid/', 'inputs': []} for i in range(MAX_FRAMES + 10)])
        self.assertEqual(len(union), MAX_FRAMES)
        # Ad and widget frames never push out the card frame or the page that holds it; the oldest others go first.
        self.assertIn('https://pay.invalid/card', union)
        self.assertIn('https://shop.invalid/checkout', union)
        self.assertNotIn('https://shop.invalid/thanks', union)
        self.assertNotIn('https://f0.invalid/', union)
        self.assertIn(f'https://f{MAX_FRAMES + 9}.invalid/', union)
        # A card frame that loads last still gets in.
        merge_frames(union, [{'url': 'https://late.invalid/card', 'parentUrl': 'https://shop.invalid/checkout',
                              'inputs': [{'tag': 'input', 'autocomplete': 'cc-number'}]}])
        self.assertIn('https://late.invalid/card', union)
        merge_frames(union, [{'url': 'https://pay.invalid/card', 'inputs': [{'tag': 'input', 'name': f'n{i}'} for i in range(MAX_FRAME_INPUTS + 5)]}])
        self.assertEqual(len(union['https://pay.invalid/card']['inputs']), MAX_FRAME_INPUTS)


# ---- Follow mode: one capture across every page, rolled over per checkout ----

class Emitter:
    def __init__(self): self.handlers = {}
    def on(self, event, fn): self.handlers.setdefault(event, []).append(fn)
    def remove_listener(self, event, fn):
        if fn in self.handlers.get(event, []): self.handlers[event].remove(fn)
    def emit(self, event, *args):
        for fn in list(self.handlers.get(event, [])): fn(*args)


class FakeFrame:
    def __init__(self, page): self.page, self.parent_frame, self.name = page, None, ''
    @property
    def url(self): return self.page.url
    async def evaluate(self, script, limit): return {'count': 0, 'inputs': []}


class FakePage(Emitter):
    def __init__(self, url):
        super().__init__()
        self.url, self.closed = url, False
        self.main_frame = FakeFrame(self)
    @property
    def frames(self): return [self.main_frame]
    def is_closed(self): return self.closed


class FakeRequest:
    def __init__(self, url, page, body=None):
        self.url, self.page, self.post_data_buffer = url, page, body
        self.method, self.resource_type, self.timing, self.failure = ('POST' if body else 'GET'), 'fetch', {}, None
    @property
    def frame(self): return self.page.main_frame
    async def headers_array(self): return [{'name': 'Content-Type', 'value': 'application/json'}]
    async def response(self): return None


class FakeContext(Emitter):
    def __init__(self, pages): super().__init__(); self.pages = pages


class FollowBrowserCaptureTests(unittest.TestCase):
    """mcp_capture.BrowserCapture in follow mode, with fake pages: no browser, no network."""
    def test_every_page_is_recorded_and_nothing_is_written_until_saved(self):
        from mcp_capture import BrowserCapture

        class Following(BrowserCapture):
            async def connect(self): pass

        async def run(temp):
            shop, panel = FakePage('https://shop.invalid/'), FakePage('chrome-extension://abcdefghijklmnop/popup.html')
            context = FakeContext([shop, panel])
            capture = Following('http://127.0.0.1:9222', temp)
            capture.browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
            await capture.start(follow=True, persist=False)
            self.assertIn(shop, capture.recording['pages'])
            self.assertNotIn(panel, capture.recording['pages'], 'extension pages are never recorded')
            popup = FakePage('about:blank')  # A popup opened later; it navigates after it opens.
            context.pages.append(popup)
            context.emit('page', popup)
            popup.url = 'https://pay.invalid/checkout'
            for page, url in ((shop, 'https://shop.invalid/cart'), (popup, 'https://pay.invalid/v1/tokens')):
                request = FakeRequest(url, page, b'{"field":"synthetic"}')
                page.emit('request', request)
                page.emit('requestfinished', request)
            await asyncio.sleep(0.05)
            entries = capture.recording['har']['log']['entries']
            self.assertEqual([entry['_page'] for entry in entries], ['P1', 'P2'])
            self.assertEqual(entries[1]['_frameUrl'], 'https://pay.invalid/checkout')
            self.assertEqual(list(Path(temp).glob('*.har')), [], 'nothing on disk while recording')
            discarded = await capture.stop('limit', save=False)
            self.assertIsNone(discarded['path'])
            self.assertEqual(list(Path(temp).glob('*.har')), [], 'a discarded capture is never written')
            self.assertEqual(shop.handlers.get('request'), [])
            self.assertEqual(context.handlers.get('page'), [])
            await capture.start(follow=True, persist=False)
            kept = await capture.stop('finished', save=True)
            self.assertTrue(Path(kept['path']).is_file())
            self.assertTrue(json.loads(Path(kept['path']).read_text())['log']['_capture']['follow'])

        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(temp))


class FollowCapture(FakeCapture):
    created = 0

    def __init__(self, endpoint, directory, **kwargs):
        super().__init__(endpoint, directory, **kwargs)
        self.starts, self.stops, self.on_start, self.connects = [], [], None, 0

    async def start(self, follow=False, persist=True, **kwargs):
        FollowCapture.created += 1
        cid = 'CAP%032x' % FollowCapture.created
        self.starts.append({'follow': follow, 'persist': persist, **({'frames': kwargs['frames']} if 'frames' in kwargs else {})})
        if self.on_start: self.on_start()
        self.recording = {'id': cid, 'follow': follow, 'har': {'log': {'entries': [], '_capture': {
            'omittedRequests': 0, 'excludedRequests': 0, 'bodyErrors': 0, 'maxEntries': 2000,
            'capturedBodyBytes': 0, 'maxTotalBodyBytes': 100000000}}}}
        return {'captureId': cid}

    async def stop(self, reason, save=True):
        record, self.recording = self.recording, None
        self.last_frames = [{'url': 'https://pay.invalid/card', 'inputs': [{'tag': 'input', 'autocomplete': 'cc-number'}]}]
        self.stops.append({'reason': reason, 'save': save, 'captureId': record['id'],
                           'sessionId': (record['har']['log']['_capture'].get('testContext') or {}).get('sessionId')})
        return {'captureId': record['id'], 'path': str(self.directory / (record['id'] + '.har')) if save else None,
                'saved': save, 'entries': 0, 'incompleteEntries': 0, 'omittedRequests': 0, 'excludedRequests': 0,
                'bodyErrors': 0}

    async def frames(self): return []

    connect_delay = 0

    async def connect(self):
        self.connects += 1
        if self.connect_delay: await asyncio.sleep(self.connect_delay)


class FollowModeTests(unittest.TestCase):
    """TestRecording follow mode with a fake multi-page capture and a fake adapt callable."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.calls, self.results = [], []
        def adapt(capture_id, log=None, environment=None):
            self.calls.append({'captureId': capture_id, 'live': log is not None})
            return self.results.pop(0) if self.results else {'status': 'no-card-traffic'}
        self.adapt = adapt
        self.rec = self.recorder()
    def recorder(self, **options):
        return TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FollowCapture, adapt=self.adapt,
                             adapt_interval=0, auto_follow=True, **options)
    def tearDown(self):
        self.rec.close()
        self.temp.cleanup()
    def until(self, predicate, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            if predicate(): return True
            time.sleep(.05)
        return False
    def follow(self, sid='RSFIRST', card=True):
        return self.rec.follow({'sessionId': sid, 'environment': 'sandbox', 'card': card})
    def add_body(self):
        self.rec.browser.recording['har']['log']['entries'].append(
            {'request': {'method': 'POST', 'postData': {'text': '{"pan":"fixture"}'}}, '_state': 'finished'})
    def starts(self): return self.rec.browser.starts if self.rec.browser else []
    def stops(self): return self.rec.browser.stops if self.rec.browser else []

    def test_starts_by_itself_for_a_card_session_across_every_page(self):
        status = self.follow(card=False)
        self.assertTrue(self.until(lambda: 'no card stand-in' in (self.rec.status()['followMode']['reason'] or '')))
        self.assertEqual(self.starts(), [])
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        self.assertEqual(self.starts(), [{'follow': True, 'persist': False}])
        self.assertTrue(self.rec.status()['follow'])
        self.assertEqual(self.rec.browser.recording['har']['log']['_capture']['testContext'],
                         {'sessionId': 'RSFIRST', 'environment': 'sandbox'})
        with self.assertRaises(RecordingError): self.rec.start({'requestId': str(uuid.uuid4()), 'url': 'https://m.invalid/'})
        with self.assertRaises(RecordingError): self.rec.stop()
        self.follow()  # The same session again changes nothing.
        time.sleep(.3)
        self.assertEqual(len(self.starts()), 1)

    def test_terminal_result_saves_and_rolls_over_keeping_the_last_result(self):
        self.results = [{'status': 'adapted', 'session': {'id': 'RSNEW', 'allowedHosts': ['pay.invalid']}}]
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        first = self.rec.status()['captureId']
        self.add_body()
        self.assertTrue(self.until(lambda: len(self.starts()) == 2 and self.rec.status()['state'] == 'recording'))
        self.assertEqual(self.stops()[0], {'reason': 'finished', 'save': True, 'captureId': first, 'sessionId': 'RSFIRST'})
        status = self.rec.status()
        self.assertEqual(status['lastAdapt']['status'], 'adapted')
        self.assertEqual(status['lastAdapt']['captureId'], first)
        self.assertEqual(status['lastSaved']['captureId'], first)
        self.assertNotIn('adapt', status, 'the new capture shows no checking state over the last result')
        self.assertEqual(len(self.calls), 1, 'no save-time run after a final live result')

    def test_cap_or_age_without_card_traffic_discards_and_restarts(self):
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        self.add_body()
        self.assertTrue(self.until(lambda: len(self.calls) == 1))
        self.rec.browser.recording['har']['log']['_capture']['omittedRequests'] = 1
        self.assertTrue(self.until(lambda: len(self.starts()) == 2))
        self.assertEqual((self.stops()[0]['reason'], self.stops()[0]['save']), ('limit-hard', False))
        self.rec.close()
        self.rec = self.recorder(follow_max_age=1)
        self.follow()
        self.assertTrue(self.until(lambda: len(self.starts()) >= 2))
        self.assertEqual((self.stops()[0]['reason'], self.stops()[0]['save']), ('limit', False))

    def test_cap_while_waiting_saves_and_decides_on_the_finished_capture(self):
        self.results = [{'status': 'waiting', 'message': 'Card number seen; waiting for the security code.'},
                        {'status': 'needs-review', 'message': 'Nothing was deployed.'}]
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        self.add_body()
        self.assertTrue(self.until(lambda: self.rec.status().get('adapt', {}).get('status') == 'waiting'))
        self.rec.browser.recording['har']['log']['_capture']['omittedRequests'] = 1
        self.assertTrue(self.until(lambda: self.rec.status().get('lastAdapt', {}).get('status') == 'needs-review'))
        self.assertEqual((self.stops()[0]['reason'], self.stops()[0]['save']), ('limit-waiting', True))
        self.assertEqual(self.calls[-1]['live'], False)
        self.assertTrue(self.until(lambda: len(self.starts()) == 2))

    def test_session_change_finishes_and_restarts_with_the_new_session(self):
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        self.follow('RSSECOND')
        self.assertTrue(self.until(lambda: len(self.starts()) == 2 and self.rec.status()['state'] == 'recording'))
        self.assertEqual((self.stops()[0]['reason'], self.stops()[0]['save']), ('session-changed', False))
        self.assertEqual(self.rec.browser.recording['har']['log']['_capture']['testContext']['sessionId'], 'RSSECOND')

    def test_pause_stops_watching_until_resumed_and_allows_a_single_tab_test(self):
        self.follow()
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
        self.rec.pause(True)
        self.assertTrue(self.until(lambda: self.stops() and self.rec.status()['state'] == 'idle'))
        self.assertEqual(self.stops()[0]['reason'], 'paused')
        self.follow()  # The panel keeps reporting the session; paused stays paused.
        time.sleep(.5)
        self.assertEqual(len(self.starts()), 1)
        self.assertTrue(self.rec.status()['followMode']['paused'])
        with self.assertRaises(RecordingError): self.rec.pause('no')
        self.rec.pause(False)
        self.assertTrue(self.until(lambda: len(self.starts()) == 2))

    def test_review_mode_has_no_follow(self):
        rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FollowCapture, adapt=self.adapt)
        try:
            self.assertNotIn('followMode', rec.status())
            with self.assertRaises(RecordingError): rec.follow({'sessionId': 'RSFIRST', 'environment': 'sandbox', 'card': True})
            with self.assertRaises(RecordingError): rec.pause(True)
        finally: rec.close()


class FakeResponse:
    def __init__(self, body): self.body_bytes, self.status, self.status_text = body, 200, 'OK'
    async def headers_array(self): return [{'name': 'Content-Type', 'value': 'application/octet-stream'}]
    async def body(self): return self.body_bytes


class FollowReviewFixTests(unittest.TestCase):
    """Follow-mode review fixes T1-T7, with fakes only."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.calls, self.results = [], []
        self.rec = None
    def tearDown(self):
        if self.rec: self.rec.close()
        self.temp.cleanup()
    def until(self, predicate, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            if predicate(): return True
            time.sleep(.05)
        return False
    def recorder(self, adapt, **options):
        self.rec = TestRecording('http://127.0.0.1:9222', self.temp.name, browser_factory=FollowCapture, adapt=adapt,
                                 adapt_interval=0, auto_follow=True, **options)
        return self.rec
    def follow(self, sid='RSFIRST'):
        self.rec.follow({'sessionId': sid, 'environment': 'sandbox', 'card': True})
        self.assertTrue(self.until(lambda: self.rec.status()['state'] == 'recording'))
    def add_body(self):
        self.rec.browser.recording['har']['log']['entries'].append(
            {'request': {'method': 'POST', 'postData': {'text': '{"pan":"fixture"}'}}, '_state': 'finished'})

    def test_t1_pause_cancels_the_running_check_and_keeps_card_evidence(self):
        events = []
        def adapt(capture_id, log=None, environment=None, cancel=None):
            events.append(cancel)
            stopped = cancel.wait(5)
            return {'status': 'deploy-stopped', 'message': 'Stopped before the next write.'} if stopped else {'status': 'adapted'}
        self.recorder(adapt)
        self.follow()
        self.add_body()
        self.assertTrue(self.until(lambda: events))
        started = time.monotonic()
        self.rec.pause(True)
        self.assertLess(time.monotonic() - started, 5, 'the running check was told to stop')
        self.assertTrue(events[0].is_set())
        stop = self.rec.browser.stops[0]
        self.assertEqual((stop['reason'], stop['save']), ('paused', True), 'the run reached card traffic: kept')
        self.assertEqual(self.rec.status()['state'], 'idle', 'the pause took effect before pause() answered (T6)')

    def test_t1_a_cancelled_check_without_card_traffic_is_discarded_and_old_callables_get_no_cancel(self):
        def adapt(capture_id, log=None, environment=None, cancel=None):
            cancel.wait(5)
            return {'status': 'no-card-traffic'}
        self.recorder(adapt)
        self.follow()
        self.add_body()
        self.assertTrue(self.until(lambda: self.rec.adapt_run and self.rec.adapt_run.get('cancel')))
        self.rec.pause(True)
        self.assertEqual(self.rec.browser.stops[0]['save'], False)
        self.rec.close()
        seen = []
        self.recorder(lambda capture_id, log=None, environment=None: seen.append(capture_id) or {'status': 'no-card-traffic'})
        self.assertFalse(self.rec.adapt_cancellable)
        self.follow()
        self.add_body()
        self.assertTrue(self.until(lambda: seen))

    def test_t2_a_hard_limit_is_not_deferred_by_a_running_check(self):
        release = threading.Event()
        def adapt(capture_id, log=None, environment=None):
            release.wait(5)
            return {'status': 'no-card-traffic'}
        self.recorder(adapt)
        self.follow()
        self.add_body()
        self.assertTrue(self.until(lambda: self.rec.adapt_run['task'] and not self.rec.adapt_run['task'].done()))
        record = self.rec.browser.recording
        record['har']['log']['_capture']['omittedRequests'] = 1
        self.assertEqual(self.rec._rollover_due(record), 'limit-hard')
        release.set()
        self.assertTrue(self.until(lambda: self.rec.browser.stops))
        self.assertEqual(self.rec.browser.stops[0]['reason'], 'limit-hard')

    def test_t3_no_follow_capture_starts_or_is_written_once_closing(self):
        self.recorder(lambda capture_id, log=None, environment=None: {'status': 'no-card-traffic'})
        self.rec.closing = True
        self.rec.follow({'sessionId': 'RSFIRST', 'environment': 'sandbox', 'card': True})
        time.sleep(.5)
        self.assertIsNone(self.rec.browser, 'no sync was scheduled once closing')
        self.rec.close()
        # A capture whose start completes after closing began is ended unwritten.
        self.recorder(lambda capture_id, log=None, environment=None: {'status': 'no-card-traffic'})
        loop_browser = []
        original = FollowCapture.start
        async def start_then_close(capture, *args, **kwargs):
            result = await original(capture, *args, **kwargs)
            self.rec.closing = True
            loop_browser.append(capture)
            return result
        FollowCapture.start = start_then_close
        try:
            self.rec.follow({'sessionId': 'RSFIRST', 'environment': 'sandbox', 'card': True})
            self.assertTrue(self.until(lambda: loop_browser and loop_browser[0].stops))
            self.assertEqual((loop_browser[0].stops[0]['reason'], loop_browser[0].stops[0]['save']), ('helper-stopped', False))
            self.assertNotEqual(self.rec.status()['state'], 'recording')
        finally:
            FollowCapture.start = original

    def test_t4_frames_carry_over_a_discard_rollover_of_the_same_session(self):
        self.recorder(lambda capture_id, log=None, environment=None: {'status': 'no-card-traffic'})
        self.follow()
        self.rec.browser.recording['har']['log']['_capture']['omittedRequests'] = 1
        self.assertTrue(self.until(lambda: len(self.rec.browser.starts) == 2))
        self.assertEqual(self.rec.browser.starts[1]['frames'][0]['url'], 'https://pay.invalid/card')
        self.rec.follow({'sessionId': 'RSSECOND', 'environment': 'sandbox', 'card': True})
        self.assertTrue(self.until(lambda: len(self.rec.browser.starts) == 3))
        self.assertNotIn('frames', self.rec.browser.starts[2], 'another session starts clean')

    def test_t5_ticks_do_not_pile_up_while_the_browser_is_unreachable(self):
        self.recorder(lambda capture_id, log=None, environment=None: {'status': 'no-card-traffic'})
        FollowCapture.connect_delay = 1
        try:
            for _ in range(5):
                self.rec.follow({'sessionId': 'RSFIRST', 'environment': 'sandbox', 'card': True})
            self.assertTrue(self.until(lambda: self.rec.browser is not None))
            time.sleep(.5)
            self.assertEqual(self.rec.browser.connects, 1)
        finally:
            FollowCapture.connect_delay = 0


class FollowCaptureBudgetTests(unittest.TestCase):
    """BrowserCapture follow-mode budget (T2), close (T3) and frame presence (T7) with fake pages."""
    def capture(self, temp, pages, **limits):
        from mcp_capture import BrowserCapture
        class Following(BrowserCapture):
            async def connect(self): pass
        capture = Following('http://127.0.0.1:9222', temp)
        capture.browser = SimpleNamespace(contexts=[FakeContext(pages)], is_connected=lambda: True)
        return capture

    def test_t2_static_responses_never_crowd_out_the_card_request_body(self):
        async def run(temp):
            page = FakePage('https://shop.invalid/checkout')
            capture = self.capture(temp, [page])
            await capture.start(max_total_body_bytes=4000, follow=True, persist=False)
            for i in range(20):
                for kind in ('image', 'script'):
                    request = FakeRequest(f'https://cdn.invalid/{kind}{i}', page)
                    request.resource_type = kind
                    request.response = lambda: asyncio.sleep(0, FakeResponse(b'x' * 900))
                    page.emit('request', request)
                    page.emit('requestfinished', request)
            card = FakeRequest('https://pay.invalid/v1/tokens', page, b'{"card":"' + b'9' * 500 + b'"}')
            page.emit('request', card)
            page.emit('requestfinished', card)
            await asyncio.sleep(.1)
            entries = capture.recording['har']['log']['entries']
            images = [e for e in entries if e['_resourceType'] == 'image']
            self.assertTrue(all('text' not in e['response']['content'] and e['response']['content'].get('_omitted') for e in images))
            self.assertTrue(any('_error' in e['response']['content'] for e in entries if e['_resourceType'] == 'script'),
                            'scripts still use, and can exhaust, the response budget')
            self.assertIn('postData', entries[-1]['request'], 'the card request body is kept')
            await capture.stop('limit', save=False)
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(temp))

    def test_t3_close_never_writes_a_capture_kept_in_memory(self):
        async def run(temp):
            capture = self.capture(temp, [FakePage('https://shop.invalid/')])
            await capture.start(follow=True, persist=False)
            await capture.close()
            self.assertEqual(list(Path(temp).glob('*.har')), [])
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(temp))

    def test_t7_frames_marks_rows_that_are_no_longer_in_the_page(self):
        async def run(temp):
            capture = self.capture(temp, [FakePage('https://shop.invalid/')])
            await capture.start(follow=True, persist=False, frames=[{'url': 'https://gone.invalid/card', 'inputs': []}])
            rows = {row['url']: row['present'] for row in await capture.frames()}
            self.assertEqual(rows, {'https://gone.invalid/card': False, 'https://shop.invalid/': True})
            self.assertNotIn('present', capture.recording['frames']['https://shop.invalid/'], 'only the answer is marked')
            await capture.stop('limit', save=False)
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(temp))


if __name__ == '__main__': unittest.main()
