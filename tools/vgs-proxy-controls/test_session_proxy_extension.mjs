// Offline regression tests: no browser, network, session, or real credentials.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const pac = 'https://pac.invalid/session.pac?test-only';
const credentials = {
    'vgs.invalid:3443': {username: 'fixture-vgs', password: 'fixture-vgs-secret'},
    'egress.invalid:3128': {username: 'fixture-egress', password: 'fixture-egress-secret'}
};
const proxies = {session: {scheme: 'https', host: 'vgs.invalid', port: 3443}, egress: {scheme: 'http', host: 'egress.invalid', port: 3128}};
const initial = {sessionId: 'RSFIRST', expiresAt: '2099-01-01T00:00:00Z', pacUrl: pac, pacSource: 'https://pac.invalid/session.pac', proxies, credentials};
const next = {...initial, sessionId: 'RSSECOND', pacUrl: pac + '-second', credentials: {...credentials,
    'vgs.invalid:3443': {username: 'second-vgs', password: 'second-secret'}}};
const source = `const INITIAL_SESSION = ${JSON.stringify(initial)};\nconst CATALOG = {url: 'http://127.0.0.1:1234', token: 'catalog-secret'};\n` +
    readFileSync(new URL('./session-proxy-extension/background.js', import.meta.url), 'utf8');

function event() {
    const listeners = [];
    return {listeners, addListener: listener => listeners.push(listener),
        fire: (...args) => listeners.forEach(listener => listener(...args))};
}

async function fixture(previous, noEgress = false, saved = {}, environmentSupport = false, managedRoute = false, autoAdapt = false, autoFollow = false, adaptRelaunch = false, cardAutofill = undefined) {
    const storage = structuredClone(saved);
    const cleared = [];
    let fetched = [];
    let failFetch = false;
    let config = structuredClone(previous || {
        value: {mode: 'fixed_servers'}, levelOfControl: 'controllable_by_this_extension'
    });
    const sets = [];
    const badge = {};
    let failSet = false;
    const chrome = {
        storage: {local: {
            setAccessLevel: async () => {}, get: async () => structuredClone(storage),
            set: async values => Object.assign(storage, structuredClone(values)),
            remove: async keys => keys.forEach(k => delete storage[k])
        }},
        browsingData: {remove: (options, types, callback) => {cleared.push({options, types}); callback();}},
        runtime: {id: 'fixture', getURL: path => `chrome-extension://fixture/${path}`, onMessage: event()},
        action: {onClicked: event(), setBadgeText: d => badge.text = d.text, setBadgeBackgroundColor: d => badge.color = d.color,
            setTitle: d => badge.title = d.title},
        proxy: {onProxyError: event(), settings: {
            onChange: event(),
            get: (_, done) => done(structuredClone(config)),
            set: (setting, done) => {
                if (failSet) {
                    chrome.runtime.lastError = {message: 'SECRET must not reach popup'};
                    done();
                    delete chrome.runtime.lastError;
                    return;
                }
                sets.push(structuredClone(setting));
                config = {value: structuredClone(setting.value), levelOfControl: 'controlled_by_this_extension'};
                chrome.proxy.settings.onChange.fire(config);
                done();
            },
            clear: () => { throw new Error('clear() would restore the blocking bootstrap proxy'); }
        }},
        webRequest: {onAuthRequired: event(), onCompleted: event(), onErrorOccurred: event()}
    };
    const relayed = [];
    // Per-test helper answers: the first override whose suffix ends the URL wins.
    const overrides = [];
    const helper = async (url, options) => {
        fetched.push({url, options});
        if (failFetch) throw new Error('SECRET fetch error');
        const override = overrides.find(o => url.endsWith(o.suffix));
        if (override) {
            const body = typeof override.body === 'function' ? override.body(url, options) : override.body;
            return {ok: override.status < 400, status: override.status, json: async () => structuredClone(body)};
        }
        if (url.endsWith('/collect-token')) return {ok:true,json:async()=>({accessToken:'fixture-transient',environment:'dev',tenantId:'fixture-tenant',method:'aliases'})};
        if (url.endsWith('/credentials/files')) return {ok: true, json: async () => ({credentialsDirectory: '/fixture/' + url.split('/')[4], credentialFiles: [{name: 'account.env', path: '/fixture/account.env'}]})};
        if (url.endsWith('/account')) return {ok: true, json: async () => ({configured: !url.includes('/sandbox/') && !url.includes('/live/'), connected: true})};
        return {ok: true, json: async () => url.endsWith('/config') ? structuredClone(next)
            : url.endsWith('/pac') ? {pacScript: 'function FindProxyForURL() {}', fetchedAt: '2026-01-01T00:00:00Z'}
            : {sessions: [{sessionId: 'RSSECOND', available: true}], checkedAt: '2026-01-01T00:00:00Z'}};
    };
    // In a hosted browser the helper is out of reach: a direct request fails, and the kit's relay
    // (awgHelperRelay, added over DevTools) carries each helper request and answers with awgHelperAnswer.
    // Timers do not keep the test process alive (the worker reschedules its automatic tick forever).
    const timer = (fn, ms) => { const handle = setTimeout(fn, ms); handle.unref?.(); return handle; };
    const context = vm.createContext(managedRoute ? {chrome, URL, Date, AbortSignal, Response, setTimeout: timer, clearTimeout,
        fetch: async () => { throw new Error('the helper is not reachable from a hosted browser'); },
        awgHelperRelay: payload => {
            const call = JSON.parse(payload);
            relayed.push(call);
            helper(call.url, call).then(async answer => context.awgHelperAnswer(call.id, 200, JSON.stringify(await answer.json())),
                () => context.awgHelperAnswer(call.id, 502, '{}'));
        }} : {chrome, URL, Date, AbortSignal, crypto, fetch: helper});
    let selectedSource = environmentSupport ? source.replace("token: 'catalog-secret'", "token: 'catalog-secret', environments: true, environment: 'dev'") : source;
    if (autoAdapt) selectedSource = selectedSource.replace("token: 'catalog-secret'", "token: 'catalog-secret', autoAdapt: true" + (autoFollow ? ', autoFollow: true' : '') + (adaptRelaunch ? ', adaptRelaunch: true' : ''));
    if (cardAutofill !== undefined) selectedSource = selectedSource.replace("token: 'catalog-secret'", "token: 'catalog-secret', cardAutofill: " + cardAutofill);
    if (managedRoute) {
        // A hosted browser that refuses the proxy permission: the API is absent, as it is without that permission.
        delete chrome.proxy;
        selectedSource = 'const MANAGED_ROUTE = true;\n' + selectedSource;
    }
    vm.runInContext(noEgress ? selectedSource.replace(JSON.stringify(proxies), JSON.stringify({...proxies, egress: null})) : selectedSource, context);
    await context.pacReady;
    const sender = {id: 'fixture', url: 'chrome-extension://fixture/popup.html?allow_dev_env=true'};
    return {
        chrome, context, sets, badge, storage, cleared, fetched, relayed, failFetch: () => failFetch = true,
        respond: (suffix, body, status = 200) => overrides.unshift({suffix, body, status}),
        config: () => structuredClone(config),
        fail: () => failSet = true,
        message: (message, from = sender) => new Promise(resolve => {
            const result = chrome.runtime.onMessage.listeners[0](message, from, resolve);
            if (result !== true) resolve(undefined);
        }),
        auth: (host = 'vgs.invalid', port = 3443, requestId = 'a', isProxy = true) =>
            new Promise(resolve => chrome.webRequest.onAuthRequired.listeners[0](
                {challenger: {host, port}, requestId, isProxy}, resolve))
    };
}
const plain = value => JSON.parse(JSON.stringify(value));
const controlsSender = suffix => ({id: 'fixture', url: 'chrome-extension://fixture/popup.html' + suffix});

test('normal controls fall back from saved Dev without changing the active session or route', async () => {
    const f = await fixture(undefined, false, {selectedEnvironment: 'dev'}, true);
    const before = f.config();
    const result = await f.message({type: 'refreshSessions'}, controlsSender(''));
    assert.equal(result.environment, 'sandbox');
    assert.equal(result.session.environment, 'dev');
    assert.equal(result.session.sessionId, 'RSFIRST');
    assert.deepEqual(f.config(), before);
    assert.equal(f.storage.selectedEnvironment, 'sandbox');
    assert.deepEqual(f.fetched.map(r => r.url), ['http://127.0.0.1:1234/environments/sandbox/account']);
    assert.ok(!JSON.stringify(f.storage).includes('allow_dev_env'));
});

test('only one exact true query value enables Dev, and removing it removes access', async () => {
    const f = await fixture(undefined, false, {}, true);
    for (const suffix of ['', '?allow_dev_env=false', '?allow_dev_env=TRUE', '?allow_dev_env=1',
        '?allow_dev_env=', '#allow_dev_env=true', '?allow_dev_env=true&allow_dev_env=true', '?allow_dev_env=true&allow_dev_env=false']) {
        const before = f.fetched.length;
        const result = await f.message({type: 'setEnvironment', environment: 'dev'}, controlsSender(suffix));
        assert.equal(result.ok, false, suffix);
        assert.equal(result.environment, 'sandbox', suffix);
        assert.match(result.error, /allow_dev_env=true/);
        assert.equal(f.fetched.length, before);
    }
    for (const suffix of ['?allow_dev_env=true', '?other=ok&allow_dev_env=true#settings']) {
        assert.equal((await f.message({type: 'setEnvironment', environment: 'dev'}, controlsSender(suffix))).environment, 'dev');
        assert.equal((await f.message({type: 'getState'}, controlsSender(''))).environment, 'sandbox');
    }
});

test('Dev account, token, and job requests cannot bypass the URL gate', async () => {
    const f = await fixture(undefined, false, {}, true);
    for (const type of ['connectAccount', 'getCollectToken', 'createSession', 'createCard', 'creationStatus', 'cardStatus', 'selectSession', 'getAdapters']) {
        const result = await f.message({type, environment: 'dev', requestId: '12345678-1234-1234-1234-123456789abc'}, controlsSender(''));
        assert.equal(result.ok, false, type);
        assert.match(result.error, /allow_dev_env=true/);
    }
    assert.equal(f.fetched.length, 0);
});

test('a legacy Dev-only helper is never used as Sandbox after fallback', async () => {
    const f = await fixture();
    const result = await f.message({type: 'refreshSessions'}, controlsSender(''));
    assert.equal(result.environment, 'sandbox');
    assert.ok(result.catalogError);
    assert.equal(f.fetched.length, 0);
});

test('a Dev flag on a different extension page or origin is rejected', async () => {
    const f = await fixture();
    for (const url of ['chrome-extension://fixture/other.html?allow_dev_env=true',
        'chrome-extension://other/popup.html?allow_dev_env=true',
        'https://fixture/popup.html?allow_dev_env=true']) {
        assert.equal(await f.message({type: 'setMode', mode: 'direct'}, {id: 'fixture', url}), undefined);
    }
    assert.equal(f.config().value.mode, 'pac_script');
});

test('fresh profile starts with the exact mandatory PAC', async () => {
    const f = await fixture();
    assert.deepEqual(f.sets, [{scope: 'regular', value: {mode: 'pac_script', pacScript: {url: pac, mandatory: true}}}]);
    assert.equal(f.badge.text, 'PAC');
});

for (const [mode, badge] of Object.entries({session: 'VGS', egress: 'EGR', direct: 'OFF', pac: 'PAC'})) {
    test(`${mode} applies the correct route and persists after worker restart`, async () => {
        const f = await fixture();
        assert.equal((await f.message({type: 'setMode', mode})).mode, mode);
        const expected = mode === 'pac' ? {mode: 'pac_script', pacScript: {url: pac, mandatory: true}}
            : mode === 'direct' ? {mode: 'direct'}
            : {mode: 'fixed_servers', rules: {singleProxy: proxies[mode], bypassList: []}};
        assert.deepEqual(f.config().value, expected);
        const restarted = await fixture(f.config());
        assert.equal(restarted.sets.length, 0);
        assert.equal(restarted.badge.text, badge);
    });
    test(`${mode} authenticates only the permitted proxy endpoints`, async () => {
        const f = await fixture();
        await f.message({type: 'setMode', mode});
        for (const [role, endpoint] of Object.entries(proxies)) {
            const expected = mode === 'pac' || mode === role
                ? {authCredentials: credentials[endpoint.host + ':' + endpoint.port]} : {cancel: true};
            assert.deepEqual(plain(await f.auth(endpoint.host.toUpperCase(), endpoint.port, role)), expected);
        }
        assert.deepEqual(plain(await f.auth('other.invalid')), {cancel: true});
        assert.deepEqual(plain(await f.auth('vgs.invalid', 8443)), {cancel: true});
        assert.deepEqual(plain(await f.auth('vgs.invalid', 3443, 'origin', false)), {});
    });
}

test('missing egress is disabled and never silently becomes direct', async () => {
    const f = await fixture(undefined, true);
    assert.equal((await f.message({type: 'setMode', mode: 'egress'})).ok, false);
    assert.deepEqual(plain((await f.message({type: 'getState'})).availableModes), ['pac', 'session', 'direct']);
    assert.equal(f.config().value.mode, 'pac_script');
    assert.deepEqual(plain(await f.auth('egress.invalid', 3128)), {cancel: true});
});

test('auth retries are bounded per request and endpoint, then cleaned up', async () => {
    const f = await fixture();
    assert.ok((await f.auth()).authCredentials);
    assert.deepEqual(plain(await f.auth()), {cancel: true});
    f.chrome.webRequest.onCompleted.fire({requestId: 'a'});
    assert.ok((await f.auth()).authCredentials);
    f.chrome.webRequest.onErrorOccurred.fire({requestId: 'a'});
    assert.ok((await f.auth()).authCredentials);
});

test('rapid mode selections finish in the last selected mode', async () => {
    const f = await fixture();
    const modes = ['direct', 'session', 'egress', 'pac'];
    const results = await Promise.all(modes.map(mode => f.message({type: 'setMode', mode})));
    assert.deepEqual(results.map(r => r.mode), modes);
    assert.equal(f.config().value.mode, 'pac_script');
});

test('rejected change reports actual state without leaking the error', async () => {
    const f = await fixture();
    f.fail();
    const result = await f.message({type: 'setMode', mode: 'direct'});
    assert.equal(result.ok, false);
    assert.equal(result.mode, 'pac');
    assert.ok(!JSON.stringify(result).includes('SECRET'));
});

test('only controls may change routing; responses contain no endpoints or credentials', async () => {
    const f = await fixture();
    assert.equal(await f.message({type: 'setMode', mode: 'direct'}, {id: 'other', url: 'https://example.invalid'}), undefined);
    assert.equal(await f.message({type: 'setMode', mode: 'direct'}, {id: 'fixture', url: 'https://example.invalid'}), undefined);
    const result = await f.message({type: 'getState'});
    for (const secret of ['fixture-vgs-secret', 'fixture-egress-secret', 'catalog-secret', '?test-only']) assert.ok(!JSON.stringify(result).includes(secret));
    assert.equal((await f.message({type: 'setMode', mode: 'bad'})).ok, false);
});

test('foreign settings are reported unavailable and do not supply auth', async () => {
    const f = await fixture({value: {mode: 'direct'}, levelOfControl: 'controlled_by_other_extensions'});
    assert.equal(f.sets.length, 0);
    assert.equal((await f.message({type: 'getState'})).mode, 'unavailable');
    assert.deepEqual(plain(await f.auth()), {cancel: true});
});

test('session selection preserves mode, clears scoped auth, and survives restart', async () => {
    for (const mode of ['pac', 'session', 'egress', 'direct']) {
        const f = await fixture();
        await f.message({type: 'setMode', mode});
        const result = await f.message({type: 'selectSession', sessionId: 'RSSECOND'});
        assert.equal(result.ok, true);
        assert.equal(result.mode, mode);
        assert.equal(result.session.sessionId, 'RSSECOND');
        assert.deepEqual(plain(f.cleared), [{options: {since: 0, origins: ['https://vgs.invalid:3443', 'http://egress.invalid:3128']}, types: {cookies: true}}]);
        assert.equal(f.storage.selectedSession.sessionId, 'RSSECOND');
        const restarted = await fixture(f.config(), false, f.storage);
        assert.equal((await restarted.message({type: 'getState'})).session.sessionId, 'RSSECOND');
        assert.equal((await restarted.message({type: 'getState'})).mode, mode);
        if (['pac', 'session'].includes(mode)) assert.equal((await restarted.auth()).authCredentials.username, 'second-vgs');
    }
});
test('failed refresh disables stale choices; failed selection keeps route and auth', async () => {
    const f = await fixture();
    assert.equal((await f.message({type: 'refreshSessions'})).sessions.length, 1);
    f.failFetch();
    const refreshed = await f.message({type: 'refreshSessions'});
    assert.equal(refreshed.sessions.length, 0);
    assert.ok(refreshed.catalogError);
    const result = await f.message({type: 'selectSession', sessionId: 'RSSECOND'});
    assert.equal(result.ok, false);
    assert.equal(result.session.sessionId, 'RSFIRST');
    assert.equal(result.mode, 'pac');
    assert.ok(!JSON.stringify(result).includes('SECRET'));
});
test('interrupted session switch stays blocked across restart', async () => {
    const f = await fixture({value: {mode: 'fixed_servers', rules: {singleProxy: {scheme: 'http', host: '127.0.0.1', port: 9}}}, levelOfControl: 'controlled_by_this_extension'}, false, {selectedSession: next, switchInProgress: true});
    assert.equal(f.sets.length, 1);
    assert.equal((await f.message({type: 'getState'})).mode, 'unavailable');
    assert.deepEqual(plain(await f.auth()), {cancel: true});
});


test('extension reload restores the saved route instead of reverting to PAC', async () => {
    const f = await fixture();
    await f.message({type: 'setMode', mode: 'direct'});
    const reloaded = await fixture(undefined, false, f.storage);
    assert.equal((await reloaded.message({type:'getState'})).mode, 'direct');
});


test('environment selection persists without changing browser route or requesting unconfigured lists', async () => {
    const f = await fixture(undefined, false, {}, true);
    await f.message({type: 'setMode', mode: 'session'});
    const before = f.config();
    const selected = await f.message({type: 'setEnvironment', environment: 'live'});
    assert.equal(selected.environment, 'live'); assert.equal(selected.account.configured, false);
    assert.deepEqual(f.config(), before); assert.equal(selected.session.environment, 'dev');
    assert.deepEqual(plain(selected.sessions), []);
    assert.equal(f.fetched.at(-1).url, 'http://127.0.0.1:1234/environments/live/account');
    assert.ok(!f.fetched.some(v => v.url.endsWith('/live/sessions')));
    const restarted = await fixture(before, false, f.storage, true);
    assert.equal((await restarted.message({type: 'getState'})).environment, 'live');
    const pac = await f.message({type: 'getPac'}); assert.equal(pac.ok, true);
    assert.ok(f.fetched.at(-1).url.includes('/environments/dev/sessions/RSFIRST/pac'));
    assert.equal((await f.message({type: 'setEnvironment', environment: 'production'})).ok, false);
    assert.equal((await f.message({type: 'createSession', environment: 'dev', options: {}})).ok, false);
    assert.deepEqual(f.config(), before);
});

test('manual egress is saved without changing the route, scoped by mode, and survives restart', async () => {
    const f = await fixture();
    const settings = {source:'custom', scheme:'http', host:'custom.invalid', port:8080, username:'custom-user', password:'manual-secret'};
    const saved = await f.message({type:'configureEgress',settings});
    assert.equal(saved.ok,true); assert.equal(saved.mode,'pac');
    assert.equal(saved.egress.source,'custom'); assert.equal(saved.egress.hasCredentials,true);
    assert.ok(!JSON.stringify(saved).includes('manual-secret')); assert.ok(!JSON.stringify(saved).includes('custom-user'));
    assert.deepEqual(plain(await f.auth('custom.invalid',8080,'custom-pac')),{cancel:true});
    await f.message({type:'setMode',mode:'egress'});
    assert.deepEqual(f.config().value.rules.singleProxy,{scheme:'http',host:'custom.invalid',port:8080});
    assert.equal((await f.auth('custom.invalid',8080,'custom')).authCredentials.password,'manual-secret');
    assert.deepEqual(plain(await f.auth('egress.invalid',3128,'old')),{cancel:true});
    const restarted = await fixture(f.config(),false,f.storage);
    assert.equal((await restarted.message({type:'getState'})).mode,'egress');
    assert.equal((await restarted.auth('custom.invalid',8080,'after-restart')).authCredentials.username,'custom-user');
    assert.equal((await restarted.message({type:'configureEgress',settings:{...settings,username:undefined,password:undefined,keepCredentials:true}})).ok,true);
    const switched = await restarted.message({type:'selectSession',sessionId:'RSSECOND'});
    assert.equal(switched.mode,'egress'); assert.equal(switched.egress.source,'custom');
    assert.equal((await restarted.message({type:'configureEgress',settings:{source:'session'}})).egress.source,'session');
    assert.deepEqual(restarted.config().value.rules.singleProxy,proxies.egress);
});
test('manual credentials on a shared endpoint never replace the session PAC credentials', async () => {
    const f = await fixture();
    await f.message({type:'configureEgress',settings:{source:'custom',...proxies.egress,username:'alternate',password:'alternate-secret'}});
    assert.equal((await f.auth('egress.invalid',3128,'pac')).authCredentials.username,'fixture-egress');
    await f.message({type:'setMode',mode:'egress'});
    assert.equal((await f.auth('egress.invalid',3128,'manual')).authCredentials.username,'alternate');
    const before = f.cleared.length;
    await f.message({type:'setMode',mode:'pac'});
    assert.ok(f.cleared.length > before);
    assert.equal((await f.auth('egress.invalid',3128,'pac-again')).authCredentials.username,'fixture-egress');
});
test('manual egress validates endpoints and credentials before touching routing', async () => {
    const f = await fixture(undefined,true);
    const base = {source:'custom',scheme:'http',host:'custom.invalid',port:8080};
    for (const settings of [{...base,host:'https://bad.invalid'},{...base,port:0},{...base,port:2.5},{...base,username:'user'},{...base,keepCredentials:true},{...base,host:'vgs.invalid',port:3443}]) {
        const before = f.sets.length;
        assert.equal((await f.message({type:'configureEgress',settings})).ok,false);
        assert.equal(f.sets.length,before);
    }
    assert.equal((await f.message({type:'configureEgress',settings:base})).ok,true);
    assert.equal((await f.message({type:'setMode',mode:'egress'})).mode,'egress');
    assert.deepEqual(plain(await f.auth('custom.invalid',8080)),{cancel:true});
    assert.equal((await f.message({type:'configureEgress',settings:{source:'session'}})).ok,false);
    assert.equal((await f.message({type:'getState'})).mode,'egress');
});

 test('Collect authorization is transient, sender-scoped and rejects stale environments', async () => {
    const f = await fixture(undefined,false,{},true);
    const result = await f.message({type:'getCollectToken',environment:'dev',tenantId:'fixture-tenant',method:'aliases'});
    assert.equal(result.accessToken,'fixture-transient');
    assert.equal(result.mode,undefined);
    assert.equal(JSON.stringify(f.storage).includes('fixture-transient'),false);
    assert.equal(JSON.stringify(await f.message({type:'getState'})).includes('fixture-transient'),false);
    const count=f.fetched.length;
    assert.equal(await f.message({type:'getCollectToken',environment:'dev',tenantId:'fixture-tenant',method:'aliases'},{id:'fixture',url:'https://merchant.invalid'}),undefined);
    assert.equal((await f.message({type:'getCollectToken',environment:'sandbox',tenantId:'fixture-tenant',method:'aliases'})).ok,false);
    assert.equal(f.fetched.length,count);
    const call=f.fetched.find(r=>r.url.endsWith('/collect-token'));
    assert.equal(call.url,'http://127.0.0.1:1234/environments/dev/collect-token');
    assert.equal(call.options.body,JSON.stringify({tenantId:'fixture-tenant',method:'aliases'}));
 });

test('gateway reads use the selected environment without changing the route', async () => {
    const f = await fixture(undefined, false, {}, true);
    const before = f.config();
    const options = {tenantId:'fixtureTenant',resource:'functions',limit:50,offset:0};
    const response = await f.message({type:'readGateway',environment:'dev',options});
    assert.equal(response.ok, true);
    const call = f.fetched.find(row => row.url.endsWith('/gateway/read'));
    assert.equal(call.url, 'http://127.0.0.1:1234/environments/dev/gateway/read');
    assert.deepEqual(JSON.parse(call.options.body), options);
    assert.deepEqual(f.config(), before);
    const count = f.fetched.length;
    const stale = await f.message({type:'readGateway',environment:'sandbox',options});
    assert.equal(stale.ok, false);
    assert.equal(f.fetched.length, count);
    assert.deepEqual(f.config(), before);
});

test('session detail reads are sender-scoped, environment-scoped and preserve routing', async () => {
    const f = await fixture(undefined,false,{},true);
    const before = f.config();
    const result = await f.message({type:'getSessionDetails',environment:'dev',sessionId:'RSSECOND'});
    assert.equal(result.ok,true);
    assert.ok(f.fetched.some(row => row.url === 'http://127.0.0.1:1234/environments/dev/sessions/RSSECOND/details'));
    assert.deepEqual(f.config(),before);
    const count = f.fetched.length;
    assert.equal((await f.message({type:'getSessionDetails',environment:'live',sessionId:'RSSECOND'})).ok,false);
    assert.equal((await f.message({type:'getSessionDetails',environment:'dev',sessionId:'../RSSECOND'})).ok,false);
    assert.equal(await f.message({type:'getSessionDetails',environment:'dev',sessionId:'RSSECOND'},{id:'fixture',url:'https://merchant.invalid'}),undefined);
    assert.equal(f.fetched.length,count);
    assert.deepEqual(f.config(),before);
});

test('a managed route works without the proxy API: the session route is shown and cannot be changed', async () => {
    const f = await fixture(undefined, false, {}, false, true);
    const state = await f.message({type: 'getState'});
    assert.equal(state.mode, 'session');
    assert.equal(state.managedRoute, true);
    assert.equal(state.canControl, false);
    assert.equal(f.badge.text, 'VGS');
    assert.equal((await f.message({type: 'setMode', mode: 'direct'})).ok, false);
    assert.equal((await f.message({type: 'getState'})).mode, 'session');
    // The session's proxy login is still answered, and only for the session's proxy.
    assert.deepEqual(plain(await f.auth()), {authCredentials: credentials['vgs.invalid:3443']});
    assert.deepEqual(plain(await f.auth('egress.invalid', 3128, 'b')), {cancel: true});
});

test('a managed route reaches the helper through the relay, never directly', async () => {
    const f = await fixture(undefined, false, {}, false, true);
    const result = await f.message({type: 'refreshSessions'});
    assert.equal(result.catalogError, null);
    assert.ok(result.sessions.some(session => session.sessionId === 'RSSECOND'));
    const call = f.relayed.find(entry => entry.url.endsWith('/sessions'));
    assert.equal(call.method, 'GET');
    assert.equal(call.body, null);
    assert.equal(call.headers.Authorization, 'Bearer catalog-secret');
    // A helper failure carried back by the relay is reported like any other helper failure.
    f.failFetch();
    const failed = await f.message({type: 'refreshSessions'});
    assert.match(failed.catalogError, /Could not refresh sessions/);
    assert.doesNotMatch(JSON.stringify(failed), /SECRET|catalog-secret/);
});


test('saved credentials refresh is local, environment-scoped and preserves the current route', async () => {
    const f = await fixture(undefined, false, {}, true);
    await f.message({type: 'setEnvironment', environment: 'live'});
    const before = f.sets.length;
    const result = await f.message({type: 'listAccountFiles', environment: 'live'});
    assert.equal(result.account.credentialFiles[0].name, 'account.env');
    assert.equal(f.fetched.at(-1).url, 'http://127.0.0.1:1234/environments/live/credentials/files');
    assert.equal(f.sets.length, before);
    const count = f.fetched.length;
    const stale = await f.message({type: 'listAccountFiles', environment: 'dev'});
    assert.equal(stale.ok, false);
    assert.equal(f.fetched.length, count);
});


// The Add card form, run against a stand-in for the page and for VGS Collect. No card data or network is involved.
function cardForm(cardStatus) {
    const nodes = new Map();
    const element = id => {
        if (!nodes.has(id)) nodes.set(id, {id, textContent: '', hidden: false, value: '', open: false, inert: false, children: [],
            parentElement: {hidden: false}, setAttribute() {}, addEventListener() {}, append() {}, remove() {},
            replaceChildren(...items) { this.children = items; }, querySelectorAll: () => []});
        return nodes.get(id);
    };
    const calls = [], messages = [];
    const sdk = {logLevel() {}, create(tenant, environment, callback) {
        const fields = [];
        const state = () => callback(Object.fromEntries(fields.map(field => [field.name, {isValid: true, isTouched: true, bin: '411111', cardType: 'visa'}])));
        return {
            field(selector, options) { fields.push(options); return {promise: Promise.resolve().then(state), update() {}}; },
            createCard(auth, success) { calls.push({api: 'cards', fields: fields.map(f => f.name)}); success(cardStatus, {errors: [{status: '403'}]}); },
            createAliases(auth, success) {
                calls.push({api: 'aliases', fields: fields.map(f => f.name), defaults: fields.map(f => f.defaultValue)});
                success(201, {card_number: 'tok_sandbox_panfixture123', card_cvc: 'tok_sandbox_cvcfixture123'});
            },
            unmount() {}};
    }};
    const context = vm.createContext({console, setTimeout, clearTimeout, VGSCollect: sdk,
        document: {getElementById: element, querySelectorAll: () => [],
            createElement: () => ({append() {}, remove() {}, setAttribute() {}, addEventListener() {}}),
            head: {append(script) { script.onload(); }}},
        chrome: {runtime: {getURL: path => 'chrome-extension://fixture/' + path, sendMessage: async message => {
            messages.push(message);
            return message.type === 'getCollectToken' ? {ok: true, environment: message.environment, tenantId: message.tenantId,
                method: message.method, accessToken: 'fixture-transient-token'} : {ok: true, cards: []};
        }}}});
    context.globalThis = context;
    vm.runInContext(readFileSync(new URL('./session-proxy-extension/collect-card.js', import.meta.url), 'utf8') + '\nglobalThis.collectCard = collectCard;', context);
    const settled = () => new Promise(resolve => setTimeout(resolve, 5));
    return {form: context.collectCard, calls, messages, settled, status: () => element('collect-status').textContent,
        expiryHidden: () => element('collect-expiry-row').hidden};
}
const scopes = (...names) => names.map(name => ({name, granted: true}));

test('a card the Cards API refuses for the tenant is stored through the alias API on the next attempt', async () => {
    const f = cardForm(403);
    const account = {connected: true, environment: 'sandbox', tenantId: 'tntFixture', scopes: scopes('cards:create', 'aliases:write')};
    await f.form.open('sandbox', account, () => {}, 'visa4111');
    await f.settled();
    assert.equal(f.expiryHidden(), false);
    const refusal = await f.form.submit().catch(error => error);
    assert.equal(refusal.retry, true);
    assert.match(refusal.message, /Cards API refused this tenant \(HTTP 403\).*alias API/);
    assert.deepEqual(f.calls, [{api: 'cards', fields: ['pan', 'cvc', 'exp-date']}]);
    // The form is open again with alias fields, the same public test card, and a line saying why.
    await f.settled();
    assert.equal(f.form.ready, true);
    assert.equal(f.expiryHidden(), true);
    const result = await f.form.submit();
    assert.deepEqual(f.calls[1], {api: 'aliases', fields: ['card_number', 'card_cvc'], defaults: ['4111111111111111', '123']});
    assert.deepEqual(Array.from(result.aliases, a => a.alias), ['tok_sandbox_panfixture123', 'tok_sandbox_cvcfixture123']);
    assert.deepEqual(f.messages.filter(m => m.type === 'getCollectToken').map(m => m.method), ['card', 'aliases']);
    // Nothing is saved for a card without a card ID.
    assert.equal(f.messages.some(m => m.type === 'saveCard'), false);
    // The tenant is remembered: the next card goes straight to the alias API.
    await f.form.open('sandbox', account, () => {});
    await f.settled();
    assert.equal(f.expiryHidden(), true);
    assert.match(f.status(), /Cards API refused this tenant/);
    // Another tenant is unaffected.
    await f.form.open('sandbox', {...account, tenantId: 'tntOther'}, () => {});
    await f.settled();
    assert.equal(f.expiryHidden(), false);
});

test('a Cards API refusal without the alias scope, or another failure, is not retried', async () => {
    for (const [status, names] of [[403, ['cards:create']], [500, ['cards:create', 'aliases:write']]]) {
        const f = cardForm(status);
        const account = {connected: true, environment: 'sandbox', tenantId: 'tntFixture', scopes: scopes(...names)};
        await f.form.open('sandbox', account, () => {});
        await f.settled();
        const failure = await f.form.submit().catch(error => error);
        assert.equal(failure.retry, undefined);
        assert.match(failure.message, /could not create aliases/);
        await f.settled();
        assert.equal(f.form.ready, false);
        assert.equal(f.calls.length, 1);
    }
});

// ---- Adapt to this checkout: manual review path and automatic mode ----
const CID = 'CAP' + 'c'.repeat(32);
const RID = '12345678-1234-1234-1234-123456789abc';

test('adapt and deploy messages validate input, use the recording environment and surface helper refusals', async () => {
    const f = await fixture();
    f.respond('/recording', {state: 'saved', captureId: CID, environment: 'dev'});
    await f.message({type: 'recordingStatus'});
    for (const bad of [{type: 'adaptRecording', captureId: '../x'}, {type: 'deployAdapter', captureId: CID, enable: 'yes', requestId: RID},
                       {type: 'deployAdapter', captureId: CID, enable: false, requestId: 'x'}, {type: 'adapterDeployStatus', requestId: '../../'}]) {
        const before = f.fetched.length;
        const result = await f.message(bad);
        assert.equal(result.ok, false);
        assert.equal(f.fetched.length, before);
    }
    f.respond('/recording/adapt', {captureId: CID, style: 'default-swap', deployEnabled: false});
    const adapted = await f.message({type: 'adaptRecording', captureId: CID});
    assert.equal(adapted.ok, true);
    assert.equal(adapted.adaptResult.style, 'default-swap');
    const call = f.fetched.at(-1);
    assert.equal(call.url, 'http://127.0.0.1:1234/recording/adapt');
    assert.deepEqual(JSON.parse(call.options.body), {captureId: CID});
    f.respond('/recording/adapt/deploy', {adaptError: 'Deployment from the panel is off. Start the kit with ./awg adapt (or ./awg adapt --review to deploy only from this button).'}, 403);
    const refused = await f.message({type: 'deployAdapter', captureId: CID, enable: false, requestId: RID});
    assert.equal(refused.ok, false);
    assert.match(refused.error, /\.\/awg adapt --review/);
    assert.match(refused.adaptError, /\.\/awg adapt --review/);
    f.respond('/recording/adapt/deploy', {requestId: RID, status: 'running'});
    const job = await f.message({type: 'deployAdapter', captureId: CID, enable: true, requestId: RID});
    assert.equal(job.adaptDeploy.status, 'running');
    assert.deepEqual(JSON.parse(f.fetched.at(-1).options.body), {captureId: CID, enable: true, requestId: RID});
    f.respond('/recording/adapt/deploy/' + RID, {requestId: RID, status: 'deployed', result: {adapter: {id: 'ADfixture', name: 'x'}}});
    assert.equal((await f.message({type: 'adapterDeployStatus', requestId: RID})).adaptDeploy.status, 'deployed');
    f.failFetch();
    const lost = await f.message({type: 'adapterDeployStatus', requestId: RID});
    assert.match(lost.error, /not confirmed/);
    assert.ok(!JSON.stringify(lost).includes('SECRET'));
});

test('an automatic adaptation selects the fresh session once and never reloads or submits anything', async () => {
    const f = await fixture();
    const adapted = {state: 'recording', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'adapted', adapter: {id: 'ADfixture', name: 'shop-reveal'}, session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}}};
    f.respond('/recording', adapted);
    const setsBefore = f.sets.length;
    const first = await f.message({type: 'recordingStatus'});
    assert.equal(first.ok, true);
    assert.equal(first.session.sessionId, 'RSSECOND');
    assert.deepEqual(plain(first.recording.adaptSelection), {sessionId: 'RSSECOND', status: 'selected'});
    assert.ok(f.sets.length > setsBefore, 'the route was re-applied for the new session');
    assert.ok(f.fetched.some(r => r.url.endsWith('/sessions/RSSECOND/config')));
    const configReads = f.fetched.filter(r => r.url.endsWith('/config')).length;
    const second = await f.message({type: 'recordingStatus'});
    assert.equal(second.recording.adaptSelection.status, 'selected');
    assert.equal(f.fetched.filter(r => r.url.endsWith('/config')).length, configReads, 'selection happens once per result');
    assert.ok(!f.fetched.some(r => /\/recording\/(start|stop)$/.test(r.url)), 'automatic mode never starts or stops by itself here');
    assert.ok(!f.fetched.some(r => r.options?.method === 'POST' && !r.url.includes('/recording')), 'no other writes');
});

test('a failed automatic selection is reported, not retried, and other statuses select nothing', async () => {
    const f = await fixture();
    f.respond('/recording', {state: 'saved', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'adapted', session: {id: 'RSGONE', allowedHosts: ['pay.invalid']}}});
    f.respond('/sessions/RSGONE/config', {sessionId: 'RSOTHER'});
    const result = await f.message({type: 'recordingStatus'});
    assert.equal(result.session.sessionId, 'RSFIRST');
    assert.equal(result.recording.adaptSelection.status, 'failed');
    const reads = f.fetched.length;
    await f.message({type: 'recordingStatus'});
    assert.equal(f.fetched.length, reads + 1, 'only the status is read again');
    const g = await fixture();
    g.respond('/recording', {state: 'saved', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'needs-function', session: {id: 'RSSECOND'}, unresolved: ['Write the encrypt function.']}});
    const other = await g.message({type: 'recordingStatus'});
    assert.equal(other.session.sessionId, 'RSFIRST');
    assert.equal(other.recording.adaptSelection, undefined);
});

test('automatic mode attaches the recorder to the launch tab once, without reloading it', async () => {
    const f = await fixture();
    let started = null;
    f.respond('/recording', {state: 'idle', autoAdapt: true, autoStart: {url: 'https://shop.invalid/checkout'}});
    f.respond('/recording/tabs', {tabs: [{tabId: 'TAB' + 'd'.repeat(32), url: 'https://other.invalid/'},
                                        {tabId: 'TAB' + 'e'.repeat(32), url: 'https://shop.invalid/checkout'}]});
    f.respond('/recording/start', (url, options) => { started = JSON.parse(options.body); return {state: 'starting'}; });
    const result = await f.message({type: 'recordingStatus'});
    assert.equal(result.recording.state, 'starting');
    assert.equal(started.tabId, 'TAB' + 'e'.repeat(32));
    assert.equal(started.url, undefined, 'no address: the tab is not navigated');
    assert.equal(started.sessionId, 'RSFIRST');
    assert.match(started.requestId, /^[a-f0-9-]{36}$/);
    started = null;
    await f.message({type: 'recordingStatus'});
    assert.equal(started, null, 'attached once');
    const g = await fixture();
    g.respond('/recording', {state: 'idle', autoStart: {url: 'https://shop.invalid/checkout'}});
    await g.message({type: 'recordingStatus'});
    assert.ok(!g.fetched.some(r => r.url.endsWith('/recording/tabs')), 'nothing happens without automatic mode');
});

function recordingView() {
    const elements = new Map();
    const make = tag => ({tag, children: [], hidden: false, disabled: false, textContent: '', value: '', className: '', dataset: {},
        checked: false, replaceChildren(...c) { this.children = c; }, append(...c) { this.children.push(...c); }, add(o) { this.children.push(o); },
        addEventListener() {}, setAttribute() {}, showModal() { this.open = true; }, close() { this.open = false; }});
    const document = {hidden: false, getElementById: id => { if (!elements.has(id)) elements.set(id, make('div')); return elements.get(id); },
        createElement: make};
    const context = vm.createContext({document, crypto, setTimeout, setInterval: () => 0,
        chrome: {runtime: {sendMessage: async () => ({})}}, request: async () => {}});
    vm.runInContext('let state = {recording: {}}; let busy = false;\n' +
        readFileSync(new URL('./session-proxy-extension/recording.js', import.meta.url), 'utf8'), context);
    const text = id => {
        const all = el => [el.textContent, ...el.children.flatMap(all)];
        return all(document.getElementById(id)).filter(Boolean).join(' ');
    };
    return {context, el: id => document.getElementById(id), text,
        render: (recording, extra = {}) => context.renderTestRecording({catalogAvailable: true, recording, ...extra}, false)};
}

test('adapt wording follows the style and never claims a verified adapter or accepted payment', () => {
    const view = recordingView();
    const {manual, automatic, deployed} = view.context.adaptText;
    const base = {captureId: CID, confidence: 'high', cardRequests: [{host: 'pay.invalid', method: 'POST', pathPattern: '/v1/*/pay',
        fields: [{role: 'card_number', location: 'json', path: '$.card.number', form: 'spaced'}]}], session: {allowedHosts: ['pay.invalid']}};
    assert.match(manual({...base, style: 'default-swap'}).lines[0], /posts plain card fields to pay\.invalid\. No function is needed; the host must be allowed/);
    assert.match(manual({...base, style: 'reveal'}).lines[0], /reveals POST pay\.invalid\/v1\/\*\/pay: card number at \$\.card\.number/);
    assert.match(manual({...base, style: 'encrypt-capture', unresolved: ['Write it.']}).lines[0], /encrypts the card in the browser/);
    assert.deepEqual(plain(manual({...base, style: 'encrypt-capture', unresolved: ['Write it.']}).notes), ['To do: Write it.']);
    assert.match(manual({...base, style: 'no-card-traffic'}).lines[0], /stand-in card into the card form while recording/);
    const all = [
        ...['default-swap', 'reveal', 'encrypt-capture', 'no-card-traffic'].map(style => manual({...base, style})),
        ...['checking', 'adapted', 'needs-function', 'no-card-traffic', 'unchanged', 'unconfirmed', 'failed'].map(status =>
            automatic({status, session: {id: 'RSNEW', allowedHosts: ['pay.invalid']}}, {status: 'selected'})),
        deployed({status: 'deployed', result: {adapter: {id: 'ADx', name: 'shop'}, bindingsEnabled: false}}, base)];
    for (const t of all) {
        const words = [...t.lines, ...t.items, ...t.notes].join(' ');
        assert.doesNotMatch(words, /payment (was|is) accepted|adapter is verified|verified adapter|order (was|is) placed/i);
    }
    assert.match(deployed({status: 'deployed', result: {adapter: {id: 'ADx', name: 'shop'}}}, base).lines.join(' '), /fresh session with adapter shop/);
});

test('the recording view shows automatic mode, the automatic result, and deploy only when allowed', () => {
    const view = recordingView();
    view.render({state: 'recording', captureId: CID});
    assert.equal(view.el('auto-adapt-indicator').hidden, true);
    assert.equal(view.el('adapt-auto').hidden, true);
    assert.equal(view.el('adapt-checkout').disabled, true, 'adapt waits for a saved recording');
    view.render({state: 'recording', captureId: CID, autoAdapt: true,
        adapt: {status: 'adapted', adapter: {name: 'shop-reveal'}, session: {id: 'RSNEW', allowedHosts: ['pay.invalid']}},
        adaptSelection: {sessionId: 'RSNEW', status: 'selected'}});
    assert.equal(view.el('auto-adapt-indicator').hidden, false);
    assert.match(view.text('adapt-auto'), /Adapted pay\.invalid/);
    assert.match(view.text('adapt-auto'), /Session RSNEW is now selected\. Reload the checkout and enter this session’s stand-in card again/);
    view.render({state: 'saved', captureId: CID, autoAdapt: true, adapt: {status: 'needs-function', unresolved: [{what: 'Write the encrypt function.'}]}});
    assert.match(view.text('adapt-auto'), /coding assistant connected over MCP/);
    assert.match(view.text('adapt-auto'), /Write the encrypt function\./);
    assert.equal(view.el('adapt-checkout').disabled, false);
    const summary = {captureId: CID, style: 'reveal', confidence: 'medium', plan: {destinations: ['pay.invalid'], adapter: 'shop-reveal',
        functions: [{file: 'reveal.star', sha256: 'a'.repeat(64)}], bindings: [{key: 'b0', when: {host: 'pay.invalid', method: 'POST', path: '/pay'}}]},
        session: {adapter: 'shop-reveal', allowedHosts: ['pay.invalid']}, deployEnabled: false,
        deployReason: 'Deployment from the panel is off. Start the kit with ./awg adapt (or ./awg adapt --review to deploy only from this button).'};
    view.render({state: 'saved', captureId: CID}, {adaptResult: summary});
    assert.equal(view.el('adapt-result').hidden, false);
    assert.match(view.text('adapt-result'), /Destination pay\.invalid \(guarded\).*Adapter shop-reveal.*Binding POST pay\.invalid\/pay/);
    assert.equal(view.el('adapt-deploy').hidden, true);
    assert.match(view.el('adapt-deploy-reason').textContent, /\.\/awg adapt --review/);
    view.render({state: 'saved', captureId: CID}, {adaptResult: {...summary, deployEnabled: true, deployReason: null}});
    assert.equal(view.el('adapt-deploy').hidden, false);
    assert.equal(view.el('adapt-enable').checked, false, 'bindings stay disabled unless chosen');
    view.render({state: 'saved', captureId: CID}, {adaptResult: {...summary, style: 'encrypt-capture', deployEnabled: true}});
    assert.equal(view.el('adapt-deploy').hidden, true, 'an encrypting frame is never deployable from the panel');
    view.render({state: 'saved', captureId: CID}, {adaptResult: {...summary, deployEnabled: true, deployReason: null},
        adaptDeploy: {requestId: RID, status: 'deployed', result: {adapter: {id: 'ADfixture', name: 'shop-reveal'}, bindingsEnabled: false,
            session: {adapter: 'ADfixture', allowed_hosts: ['pay.invalid']}}}});
    assert.match(view.text('adapt-deployed'), /Deployed adapter shop-reveal \(ADfixture\)/);
    assert.match(view.text('adapt-deployed'), /create a fresh session/);
    assert.equal(view.el('adapt-deploy').hidden, true);
    view.render({state: 'saved', captureId: 'CAP' + 'f'.repeat(32)});
    assert.equal(view.el('adapt-result').hidden, true, 'a new recording clears the previous result');
});

test('after adapting, the panel recommends the session PAC route for the card hosts but never switches by itself', () => {
    const view = recordingView();
    const summary = {captureId: CID, style: 'default-swap', confidence: 'high', session: {allowedHosts: ['pay.invalid']},
        cardRequests: [{host: 'pay.invalid', method: 'POST', pathPattern: '/v1/tokens', fields: []}], deployEnabled: false};
    view.render({state: 'saved', captureId: CID}, {adaptResult: summary, mode: 'session', availableModes: ['pac', 'session', 'direct'], canControl: true});
    assert.equal(view.el('adapt-pac').hidden, false);
    assert.match(view.el('adapt-pac-text').textContent, /^Only pay\.invalid needs to go through VGS\. The rest of the site can load directly or through the egress proxy/);
    assert.equal(view.el('adapt-use-pac').disabled, false);
    view.render({state: 'saved', captureId: CID}, {mode: 'pac', availableModes: ['pac', 'session', 'direct'], canControl: true});
    assert.equal(view.el('adapt-pac').hidden, true, 'already on the PAC route');
    view.render({state: 'saved', captureId: CID}, {mode: 'direct', availableModes: ['session', 'direct'], canControl: true});
    assert.equal(view.el('adapt-pac').hidden, true, 'no PAC route available');
    const view2 = recordingView();
    view2.render({state: 'saved', captureId: CID, autoAdapt: true, adapt: {status: 'adapted', adapter: {name: 'x'}, session: {id: 'RSNEW', allowedHosts: ['a.invalid', 'b.invalid']}}},
        {mode: 'direct', availableModes: ['pac', 'direct'], canControl: false});
    assert.match(view2.el('adapt-pac-text').textContent, /^Only a\.invalid, b\.invalid need to go/);
    assert.equal(view2.el('adapt-use-pac').disabled, true, 'a route the panel cannot control is not offered as a click');
    view2.render({state: 'saved', captureId: CID, autoAdapt: true, adapt: {status: 'needs-function'}}, {mode: 'direct', availableModes: ['pac']});
    assert.equal(view2.el('adapt-pac').hidden, true, 'nothing to recommend without a deployable card host');
});

test('a deployed adapter without an automatic session says exactly what to choose', () => {
    const {automatic} = recordingView().context.adaptText;
    const text = automatic({status: 'deployed-no-session', adapter: {id: 'ADfixture', name: 'shop-reveal'}, session: null,
        allowedHosts: ['pay.invalid'], message: 'The session could not be created.'}).lines.join(' ');
    assert.match(text, /Adapter shop-reveal is deployed in Sandbox, but the new session could not be created automatically/);
    assert.match(text, /create a session with adapter shop-reveal and allowed hosts pay\.invalid/);
    assert.match(text, /does not show that the gateway or the merchant accepts the card/);
});

test('waiting shows its message without any action, and neither waiting nor deployed-no-session selects a session', async () => {
    const view = recordingView();
    const message = 'Card number seen; waiting for the security code before adapting.';
    view.render({state: 'recording', captureId: CID, autoAdapt: true, adapt: {status: 'waiting', message}},
        {mode: 'direct', availableModes: ['pac', 'direct'], canControl: true});
    assert.equal(view.text('adapt-auto'), message);
    assert.equal(view.el('adapt-pac').hidden, true);
    assert.equal(view.el('adapt-checkout').disabled, true, 'still recording: nothing to click');
    for (const adapt of [{status: 'waiting', message, session: {id: 'RSSECOND'}},
                         {status: 'deployed-no-session', adapter: {id: 'ADfixture', name: 'shop'}, session: {id: 'RSSECOND'}}]) {
        const f = await fixture();
        f.respond('/recording', {state: 'recording', captureId: CID, environment: 'dev', autoAdapt: true, adapt});
        const result = await f.message({type: 'recordingStatus'});
        assert.equal(result.session.sessionId, 'RSFIRST', adapt.status);
        assert.equal(result.recording.adaptSelection, undefined);
        assert.ok(!f.fetched.some(r => r.url.endsWith('/config')), adapt.status);
    }
});

test('a host-only deployment without a session names only the hosts to allow', () => {
    const {automatic} = recordingView().context.adaptText;
    const text = automatic({status: 'deployed-no-session', adapter: null, session: {id: null, allowedHosts: ['pay.invalid']}}).lines.join(' ');
    assert.match(text, /^The card hosts are set up in Sandbox, but the new session could not be created automatically\./);
    assert.match(text, /create a session with allowed hosts pay\.invalid\./);
    assert.doesNotMatch(text, /adapter/i);
});

test('a handled automatic selection survives a worker restart and never overrides a session chosen later', async () => {
    const adapted = {state: 'saved', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'adapted', adapter: {id: 'ADfixture', name: 'shop-reveal'}, session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}}};
    const f = await fixture();
    f.respond('/recording', adapted);
    assert.equal((await f.message({type: 'recordingStatus'})).session.sessionId, 'RSSECOND');
    assert.deepEqual(plain(f.storage.adaptSelected), [CID + ':RSSECOND']);
    // The worker restarts; meanwhile the developer went back to the first session.
    const saved = structuredClone(f.storage);
    delete saved.selectedSession;
    const g = await fixture(undefined, false, saved);
    g.respond('/recording', adapted);
    const result = await g.message({type: 'recordingStatus'});
    assert.equal(result.session.sessionId, 'RSFIRST');
    assert.equal(result.recording.adaptSelection.status, 'handled');
    assert.ok(!g.fetched.some(r => r.url.endsWith('/config')), 'not selected a second time');
    const text = recordingView().context.adaptText.automatic(adapted.adapt, {status: 'handled'}).lines.join(' ');
    assert.match(text, /Select session RSSECOND in Browser Settings/);
});

test('auto-attach falls back to the origin only when exactly one tab is on it', async () => {
    for (const [tabs, expected] of [
        [[{tabId: 'TAB' + 'a'.repeat(32), url: 'https://shop.invalid/cart'}], 'TAB' + 'a'.repeat(32)],
        [[{tabId: 'TAB' + 'a'.repeat(32), url: 'https://shop.invalid/cart'}, {tabId: 'TAB' + 'b'.repeat(32), url: 'https://shop.invalid/help'}], null]]) {
        const f = await fixture();
        let started = null;
        f.respond('/recording', {state: 'idle', autoAdapt: true, autoStart: {url: 'https://shop.invalid/checkout'}});
        f.respond('/recording/tabs', {tabs});
        f.respond('/recording/start', (url, options) => { started = JSON.parse(options.body); return {state: 'starting'}; });
        await f.message({type: 'recordingStatus'});
        assert.equal(started?.tabId ?? null, expected);
    }
});

test('needs-review and deploy-stopped are explained in plain words', () => {
    const {automatic} = recordingView().context.adaptText;
    const review = automatic({status: 'needs-review', message: 'More than one host received the card.', unresolved: ['Pick the card host.']});
    assert.match(review.lines.join(' '), /automatic mode leaves this checkout to you\. Nothing was deployed\. More than one host received the card\..*Adapt to this checkout/);
    assert.deepEqual(plain(review.notes), ['To do: Pick the card host.']);
    const stopped = automatic({status: 'deploy-stopped', message: 'VGS rejected binding b0.'}).lines.join(' ');
    assert.match(stopped, /stopped and was not retried\. VGS rejected binding b0\. Check Agent Web Gateway Config/);
    const view = recordingView();
    view.render({state: 'saved', captureId: CID, autoAdapt: true, adapt: {status: 'needs-review', message: 'x'}});
    assert.equal(view.el('adapt-checkout').disabled, false, 'the review path is available');
});

test('deploy pins the reviewed draft, and a changed or locally edited draft is explained', async () => {
    const f = await fixture();
    f.respond('/recording', {state: 'saved', captureId: CID, environment: 'dev'});
    await f.message({type: 'recordingStatus'});
    const bad = await f.message({type: 'deployAdapter', captureId: CID, enable: false, requestId: RID, expected: 'x'});
    assert.equal(bad.ok, false);
    f.respond('/recording/adapt/deploy', {requestId: RID, status: 'running'});
    await f.message({type: 'deployAdapter', captureId: CID, enable: false, requestId: RID, expected: 'c'.repeat(64)});
    assert.equal(JSON.parse(f.fetched.at(-1).options.body).expected, 'c'.repeat(64));
    await f.message({type: 'deployAdapter', captureId: CID, enable: false, requestId: RID});
    assert.equal('expected' in JSON.parse(f.fetched.at(-1).options.body), false);
    const view = recordingView();
    const summary = {captureId: CID, style: 'reveal', confidence: 'medium', deployEnabled: true, deployReason: null, edited: true,
        bundleSha256: 'c'.repeat(64), warnings: ['Bindings start disabled.'], plan: {destinations: ['pay.invalid']}, session: {allowedHosts: ['pay.invalid']}};
    view.render({state: 'saved', captureId: CID}, {adaptResult: summary});
    assert.match(view.text('adapt-result'), /local edits made outside the panel/);
    assert.match(view.text('adapt-result'), /Bindings start disabled\./);
    assert.equal(view.el('adapt-deploy').hidden, false);
    view.render({state: 'saved', captureId: CID}, {adaptDeploy: {requestId: RID, status: 'failed',
        error: 'The draft changed after it was shown. Review it again before deploying.'}});
    assert.match(view.text('adapt-deployed'), /changed after it was shown.*Use Adapt to this checkout to review the current draft/);
    assert.equal(view.el('adapt-deploy').hidden, true, 'no second deploy of a draft nobody reviewed');
    assert.equal(view.el('adapt-checkout').disabled, false);
});

test('with automatic adaptation on, the worker attaches and selects with the panel never shown', async () => {
    const f = await fixture(undefined, false, {}, false, false, true);
    let started = null;
    f.respond('/recording/start', (url, options) => { started = JSON.parse(options.body); return {state: 'starting'}; });
    f.respond('/recording/tabs', {tabs: [{tabId: 'TAB' + 'e'.repeat(32), url: 'https://shop.invalid/checkout'}]});
    f.respond('/recording', {state: 'idle', autoAdapt: true, autoStart: {url: 'https://shop.invalid/checkout'}});
    await f.context.awgAutoTick();
    assert.equal(started?.tabId, 'TAB' + 'e'.repeat(32), 'attached without any panel message');
    assert.equal(started.url, undefined);
    f.respond('/recording', {state: 'recording', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'adapted', adapter: {id: 'ADfixture', name: 'x'}, session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}}});
    await f.context.awgAutoTick();
    await f.context.awgAutoTick();
    assert.equal(f.fetched.filter(r => r.url.endsWith('/sessions/RSSECOND/config')).length, 1, 'selected exactly once');
    const state = await f.message({type: 'getState'});
    assert.equal(state.session.sessionId, 'RSSECOND');
    assert.ok(!f.fetched.some(r => /\/recording\/stop$/.test(r.url)));
    // A restarted worker with the same storage neither attaches nor selects again.
    const g = await fixture(undefined, false, structuredClone(f.storage), false, false, true);
    g.respond('/recording', {state: 'recording', captureId: CID, environment: 'dev', autoAdapt: true,
        adapt: {status: 'adapted', session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}}});
    await g.context.awgAutoTick();
    assert.ok(!g.fetched.some(r => r.url.endsWith('/config') || r.url.endsWith('/recording/start')));
});

test('without automatic adaptation the worker reads no recording status by itself', async () => {
    const f = await fixture();
    await f.context.awgAutoTick();
    assert.ok(!f.fetched.some(r => r.url.endsWith('/recording')));
});

// ---- Follow mode: every tab, no URL, panel never shown ----
const follow = (f, body) => f.respond('/recording/follow', body);

test('follow mode keeps reporting the selected session with no URL and no panel, and restarts on a session change', async () => {
    const f = await fixture(undefined, false, {}, false, false, true, true);
    follow(f, {state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false, sessionId: 'RSFIRST'}});
    await f.context.awgAutoTick();
    const posts = () => f.fetched.filter(r => r.url.endsWith('/recording/follow')).map(r => JSON.parse(r.options.body));
    assert.deepEqual(posts().at(-1), {sessionId: 'RSFIRST'});
    assert.ok(!f.fetched.some(r => /\/recording\/(start|tabs)$/.test(r.url)), 'no single-tab start and no tab matching');
    // The developer selects another session in the panel: the next tick reports it, and the helper restarts there.
    await f.message({type: 'selectSession', sessionId: 'RSSECOND'});
    await f.context.awgAutoTick();
    assert.deepEqual(posts().at(-1), {sessionId: 'RSSECOND'});
    // A final result from a capture that already rolled over is still selected, once.
    follow(f, {state: 'recording', follow: true, captureId: 'CAP' + 'd'.repeat(32), autoAdapt: true,
        adapt: {status: 'no-card-traffic'}, followMode: {paused: false},
        lastAdapt: {status: 'adapted', captureId: CID, session: {id: 'RSTHIRD', allowedHosts: ['pay.invalid']}}});
    f.respond('/sessions/RSTHIRD/config', {...next, sessionId: 'RSTHIRD'});
    await f.context.awgAutoTick();
    await f.context.awgAutoTick();
    assert.equal(f.fetched.filter(r => r.url.endsWith('/sessions/RSTHIRD/config')).length, 1);
    assert.equal((await f.message({type: 'getState'})).recording.adaptSelection.status, 'selected');
});

test('pause is sent to the helper, never overridden by the worker, and survives a worker restart', async () => {
    const f = await fixture(undefined, false, {}, false, false, true, true);
    f.respond('/recording/follow/pause', {state: 'idle', autoAdapt: true, followMode: {paused: true}});
    const paused = await f.message({type: 'setFollowPaused', paused: true});
    assert.equal(paused.recording.followMode.paused, true);
    assert.deepEqual(JSON.parse(f.fetched.at(-1).options.body), {paused: true});
    assert.equal((await f.message({type: 'setFollowPaused', paused: 'yes'})).ok, false);
    // The worker restarts: it reports the session only; the pause the helper holds stays.
    const g = await fixture(undefined, false, structuredClone(f.storage), false, false, true, true);
    follow(g, {state: 'idle', autoAdapt: true, followMode: {paused: true}});
    await g.context.awgAutoTick();
    const body = JSON.parse(g.fetched.filter(r => r.url.endsWith('/recording/follow')).at(-1).options.body);
    assert.equal('paused' in body, false);
    assert.ok(!g.fetched.some(r => r.url.endsWith('/follow/pause')));
});

test('an expired session stops the watching instead of recording for it', async () => {
    const f = await fixture(undefined, false, {selectedSession: {...initial, expiresAt: '2000-01-01T00:00:00Z'}}, false, false, true, true);
    follow(f, {state: 'idle', autoAdapt: true, followMode: {paused: false}});
    await f.context.awgAutoTick();
    assert.deepEqual(JSON.parse(f.fetched.filter(r => r.url.endsWith('/recording/follow')).at(-1).options.body), {sessionId: null});
});

test('the recording view explains follow mode and offers the single-tab test only while paused', () => {
    const view = recordingView();
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false},
        lastSaved: {captureId: 'CAP' + 'b'.repeat(32)}, adapt: {status: 'no-card-traffic'},
        lastAdapt: {status: 'adapted', captureId: 'CAP' + 'b'.repeat(32), adapter: {name: 'shop'}, session: {id: 'RSNEW', allowedHosts: ['pay.invalid']}}});
    assert.equal(view.el('follow-mode').hidden, false);
    assert.match(view.el('follow-text').textContent, /Watching every tab in this browser.*never saved/);
    assert.equal(view.el('follow-pause').hidden, false);
    assert.equal(view.el('follow-resume').hidden, true);
    assert.equal(view.el('start-test').disabled, true, 'no single-tab test while watching');
    assert.equal(view.el('stop-test').disabled, true, 'a follow recording is paused, not stopped');
    assert.match(view.text('adapt-auto'), /Adapted pay\.invalid/, 'the last final result stays visible after rollover');
    assert.equal(view.el('adapt-checkout').disabled, false, 'Adapt works on the last capture saved with card traffic');
    view.render({state: 'idle', autoAdapt: true, followMode: {paused: true}});
    assert.match(view.el('follow-text').textContent, /paused\. Nothing is recorded/);
    assert.equal(view.el('follow-resume').hidden, false);
    assert.equal(view.el('start-test').disabled, false);
    view.render({state: 'recording', captureId: CID});
    assert.equal(view.el('follow-mode').hidden, true, 'nothing new without follow mode');
});

test('while watching is paused a result that completed anyway is not selected, then or after resuming', async () => {
    const f = await fixture(undefined, false, {}, false, false, true, true);
    const result = {status: 'adapted', captureId: CID, session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}};
    follow(f, {state: 'idle', autoAdapt: true, followMode: {paused: true}, lastAdapt: result});
    await f.context.awgAutoTick();
    let state = await f.message({type: 'getState'});
    assert.equal(state.session.sessionId, 'RSFIRST');
    assert.equal(state.recording.adaptSelection.status, 'handled');
    assert.match(recordingView().context.adaptText.automatic(result, state.recording.adaptSelection).lines.join(' '),
        /Select session RSSECOND in Browser Settings/);
    follow(f, {state: 'recording', follow: true, captureId: 'CAP' + 'e'.repeat(32), autoAdapt: true, followMode: {paused: false}, lastAdapt: result});
    await f.context.awgAutoTick();
    state = await f.message({type: 'getState'});
    assert.equal(state.session.sessionId, 'RSFIRST', 'resuming does not select a result from the paused time');
    assert.ok(!f.fetched.some(r => r.url.endsWith('/sessions/RSSECOND/config')));
});

// ---- Adaptation on by default: the banner above every view, and the new result lines ----
test('with follow mode on, a one-line status with Pause and the latest result shows above every view', () => {
    const view = recordingView();
    view.render({state: 'recording', captureId: CID});
    assert.equal(view.el('adapt-banner').hidden, true, 'nothing new when adaptation is off');
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false}, adapt: {status: 'no-card-traffic'}});
    assert.equal(view.el('adapt-banner').hidden, false);
    assert.match(view.el('adapt-banner-text').textContent, /^Automatic adaptation is on: watching this browser for checkouts\. Anything it deploys goes to the Sandbox tenant; nothing is submitted\.$/);
    assert.match(view.el('adapt-banner-result').textContent, /^Latest: Type the session’s stand-in card into the card form while recording/, 'no card traffic is shown too');
    assert.equal(view.el('adapt-banner-pause').hidden, false);
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false},
        lastAdapt: {status: 'adapted', captureId: 'CAP' + 'b'.repeat(32), adapter: {name: 'shop-reveal'}, bindingsEnabled: true,
                    session: {id: 'RSNEW', allowedHosts: ['pay.invalid']}}});
    assert.match(view.el('adapt-banner-result').textContent, /^Latest: Adapted pay\.invalid: adapter shop-reveal is deployed to Sandbox with its bindings enabled\.$/);
    view.render({state: 'idle', autoAdapt: true, followMode: {paused: true}});
    assert.match(view.el('adapt-banner-text').textContent, /paused/);
    assert.equal(view.el('adapt-banner-resume').hidden, false);
    assert.equal(view.el('adapt-banner-pause').hidden, true);
});

test('existing adapters, VGS session counts and an already-adapted checkout read as plain results', () => {
    const {automatic} = recordingView().context.adaptText;
    const existing = automatic({status: 'adapted', adapter: {id: 'ADx', name: 'psp-reveal', existing: true},
        session: {id: 'RSNEW', allowedHosts: ['pay.invalid']}}, {status: 'selected'}).lines.join(' ');
    assert.match(existing, /the adapter psp-reveal that already existed for this checkout is used\. Nothing new was deployed\./);
    assert.doesNotMatch(existing, /is deployed to Sandbox/);
    const counted = status => automatic({status, adapter: {name: 'x'}, session: {id: 'RSNEW', allowedHosts: ['pay.invalid']},
        sessionCounts: {reveals: 2, refusals: 1}}).lines.join(' ');
    assert.match(counted('adapted'), /VGS revealed the card on 2 requests in this session\. VGS refused 1 request in this session\./);
    assert.match(automatic({status: 'unchanged', sessionCounts: {reveals: 1, refusals: 0}}).lines.join(' '), /revealed the card on 1 request in/);
    assert.match(automatic({status: 'unchanged', sessionCounts: {reveals: 0, refusals: 0}}).lines.join(' '), /New bindings can take up to two minutes/);
    assert.doesNotMatch(automatic({status: 'unchanged', sessionCounts: null}).lines.join(' '), /two minutes|revealed/);
    assert.match(automatic({status: 'unchanged', message: 'This checkout already has an adapter.'}).lines[0], /^Ready: This checkout already has an adapter\.$/);
});

// ---- Cloud browsers (Kernel, Browserbase): relaunch mode and the relay ----
test('in relaunch mode the worker never selects the fresh session and says the cloud browser is restarting', async () => {
    const f = await fixture(undefined, false, {}, false, false, true, true, true);
    const adapted = {status: 'adapted', captureId: CID, adapter: {id: 'ADx', name: 'shop-reveal'}, bindingsEnabled: true,
        session: {id: 'RSSECOND', allowedHosts: ['pay.invalid']}};
    follow(f, {state: 'recording', follow: true, captureId: 'CAP' + 'e'.repeat(32), autoAdapt: true, adaptRelaunch: true,
        followMode: {paused: false}, lastAdapt: adapted});
    await f.context.awgAutoTick();
    await f.context.awgAutoTick();
    const state = await f.message({type: 'getState'});
    assert.equal(state.session.sessionId, 'RSFIRST');
    assert.ok(!f.fetched.some(r => r.url.endsWith('/sessions/RSSECOND/config')), 'no selection, no race with the restart');
    assert.equal(state.recording.adaptSelection.status, 'relaunch');
    const text = recordingView().context.adaptText.automatic(adapted, state.recording.adaptSelection).lines.join(' ');
    assert.match(text, /this cloud browser is restarting on the new session RSSECOND\. Open the new live-view link printed in the terminal, go back to the checkout and enter the new session’s stand-in card\./i);
    assert.doesNotMatch(text, /payment (was|is) (accepted|successful)|order (was|is) placed|went through/i);
    // A restarted worker with the same storage still does not select it.
    const g = await fixture(undefined, false, structuredClone(f.storage), false, false, true, true, true);
    follow(g, {state: 'recording', follow: true, captureId: 'CAP' + 'e'.repeat(32), autoAdapt: true, followMode: {paused: false}, lastAdapt: adapted});
    await g.context.awgAutoTick();
    assert.equal((await g.message({type: 'getState'})).recording.adaptSelection.status, 'relaunch');
    assert.ok(!g.fetched.some(r => r.url.endsWith('/config')));
});

test('in a managed (Browserbase) build the follow tick and pause go through the relay, never directly', async () => {
    const f = await fixture(undefined, false, {}, false, true, true, true, true);
    follow(f, {state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false}});
    f.respond('/recording/follow/pause', {state: 'idle', autoAdapt: true, followMode: {paused: true}});
    await f.context.awgAutoTick();
    assert.ok(f.relayed.some(call => call.url.endsWith('/recording/follow') && JSON.parse(call.body).sessionId === 'RSFIRST'));
    const paused = await f.message({type: 'setFollowPaused', paused: true});
    assert.equal(paused.recording.followMode.paused, true);
    assert.ok(f.relayed.some(call => call.url.endsWith('/recording/follow/pause')));
    assert.equal(f.relayed.every(call => call.url.startsWith('http://127.0.0.1:1234/')), true, 'only the helper address');
});

test('a manual deploy in relaunch mode tells the developer to start the cloud browser again, not to switch here', () => {
    const {deployed} = recordingView().context.adaptText;
    const text = deployed({status: 'deployed', result: {adapter: {id: 'ADx', name: 'shop'}}},
        {relaunch: true, session: {allowedHosts: ['pay.invalid']}}).lines.join(' ');
    assert.match(text, /cannot switch sessions: start the cloud browser again from the terminal with the new session/);
    assert.doesNotMatch(text, /In Browser Settings, choose Create session/);
});

// ---- Diagnosing a run that did nothing visible ----
test('the banner says when it is not actually watching, and Latest shows pending and failed checks too', () => {
    const view = recordingView();
    view.render({state: 'idle', autoAdapt: true, followMode: {paused: false, reason: 'The testing browser is not reachable yet. Watching starts when it is.'}});
    assert.equal(view.el('adapt-banner-text').textContent,
        'Automatic adaptation is on, but not watching yet: The testing browser is not reachable yet. Watching starts when it is.');
    view.render({state: 'idle', autoAdapt: true, followMode: {paused: false}});
    assert.equal(view.el('adapt-banner-text').textContent, 'Automatic adaptation is on, but not watching yet.');
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false}, pages: 0});
    assert.match(view.el('adapt-banner-text').textContent, /no web page is open in this browser yet/);
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false}, pages: 2,
        adapt: {status: 'waiting', message: 'Card number seen; waiting for the security code before adapting.'},
        lastAdapt: {status: 'adapted', captureId: 'CAP' + 'b'.repeat(32), adapter: {name: 'x'}, session: {id: 'RSNEW'}}});
    assert.match(view.el('adapt-banner-text').textContent, /^Automatic adaptation is on: watching/);
    assert.equal(view.el('adapt-banner-result').textContent, 'Latest: Card number seen; waiting for the security code before adapting.');
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false},
        adapt: {status: 'failed', message: 'Connect an account in the panel for this environment first.'}});
    assert.equal(view.el('adapt-banner-result').textContent, 'Latest: Connect an account in the panel for this environment first.');
    view.render({state: 'recording', follow: true, captureId: CID, autoAdapt: true, followMode: {paused: false},
        adapt: {status: 'checking'}, lastAdapt: {status: 'unchanged', captureId: 'CAP' + 'b'.repeat(32)}});
    assert.match(view.el('adapt-banner-result').textContent, /^Latest: Ready:/, 'checking never replaces the last result');
});

test('a card that is not the session stand-in is explained with the helper message', () => {
    const {automatic} = recordingView().context.adaptText;
    const message = 'A card number that is not this session’s stand-in was sent to pay.invalid. Enter the stand-in card shown in Browser Settings.';
    assert.deepEqual(plain(automatic({status: 'no-card-traffic', cardLikeHosts: ['pay.invalid'], message}).lines), [message]);
    assert.match(automatic({status: 'no-card-traffic', cardLikeHosts: [], message: 'x'}).lines[0], /stand-in card into the card form/);
    assert.match(automatic({status: 'no-card-traffic'}).lines[0], /stand-in card into the card form/);
});

// ---- Stand-in card fill (fill-card.js and the worker) ----
const fillSource = readFileSync(new URL('./session-proxy-extension/fill-card.js', import.meta.url), 'utf8');
function cardInput(attrs, extra = {}) {
    return {tagName: 'INPUT', nodeType: 1, parentElement: null, value: '', disabled: false, readOnly: false, events: [], clicks: 0,
        style: {display: 'block', visibility: 'visible', opacity: '1'}, box: {width: 200, height: 30},
        getAttribute: name => attrs[name] ?? null, attributes: Object.entries(attrs).map(([name, value]) => ({name, value})),
        getBoundingClientRect() { return this.box; }, dispatchEvent(event) { this.events.push(event.type); },
        click() { this.clicks++; }, focus() { this.focused = true; },
        form: {submit() { throw new Error('submitted'); }, requestSubmit() { throw new Error('submitted'); }}, ...extra};
}
function cardFrame(inputs, answer = () => ({ok: true, number: '4111111111111111', cvc: '123'}), {top = false, visibility = 'visible', activated = false} = {}) {
    const sent = [], listeners = [], timers = [], documentListeners = {}, windowListeners = {}, observers = [];
    const chrome = {runtime: {id: 'fixture', sendMessage: async message => { sent.push(message); return message.type === 'awgCardValues' ? answer(message) : undefined; },
        onMessage: {addListener: listener => listeners.push(listener)}}};
    const document = {documentElement: {}, visibilityState: visibility, querySelectorAll: () => inputs,
        addEventListener: (type, fn) => { documentListeners[type] = fn; }};
    class IntersectionObserver {
        constructor(callback, options) { this.callback = callback; this.options = options; this.targets = []; observers.push(this); }
        observe(target) { this.targets.push(target); }
    }
    const context = vm.createContext({document, chrome, location: {hostname: 'pay.invalid'}, getComputedStyle: node => node.style,
        setTimeout: fn => { timers.push(fn); return timers.length; }, MutationObserver: class { observe() {} }, IntersectionObserver,
        Event: class { constructor(type) { this.type = type; } }, navigator: {userActivation: {hasBeenActive: activated}},
        addEventListener: (type, fn) => { windowListeners[type] = fn; }, removeEventListener: () => {}});
    if (top) vm.runInContext('globalThis.top = globalThis', context);
    vm.runInContext(fillSource, context);
    const flush = async () => { while (timers.length) { timers.shift()(); await new Promise(resolve => setImmediate(resolve)); } };
    // The IntersectionObserver reports a field visible (or not).
    const see = (el, entry = {isIntersecting: true, isVisible: true}) => observers[0]?.callback([{target: el, ...entry}]);
    return {api: context.awgFillCard, sent, listeners, flush, see, documentListeners, windowListeners, observers};
}
const asked = frame => frame.sent.filter(m => m.type === 'awgCardValues').length;

test('card fields are found with the frame inventory signals, and only card fields', () => {
    const {api} = cardFrame([]);
    assert.equal(api.classify(cardInput({autocomplete: 'billing cc-number'})), 'card_number');
    assert.equal(api.classify(cardInput({autocomplete: 'cc-csc'})), 'card_cvc');
    assert.equal(api.classify(cardInput({name: 'cardnumber'})), 'card_number');
    assert.equal(api.classify(cardInput({'data-fieldtype': 'encryptedSecurityCode'})), 'card_cvc');
    assert.equal(api.classify(cardInput({'aria-label': 'Expiration date'})), 'card_expiry');
    assert.equal(api.classify(cardInput({name: 'email', autocomplete: 'email'})), null);
    assert.equal(api.classify(cardInput({name: 'cardnumber', type: 'hidden'})), null);
    assert.equal(api.classify(cardInput({autocomplete: 'cc-csc', type: 'password'})), null, 'a password-type code is not filled');
});

test('automatic fill waits until a person can see the field, and never fills invisible, tiny, transparent or background fields', async () => {
    const cases = {
        'display none': cardInput({autocomplete: 'cc-number'}, {style: {display: 'none', visibility: 'visible', opacity: '1'}}),
        'visibility hidden': cardInput({autocomplete: 'cc-number'}, {style: {display: 'block', visibility: 'hidden', opacity: '1'}}),
        'zero size': cardInput({autocomplete: 'cc-number'}, {box: {width: 0, height: 0}}),
        'tiny': cardInput({autocomplete: 'cc-number'}, {box: {width: 5, height: 5}}),
        'transparent parent': cardInput({autocomplete: 'cc-number'}, {parentElement: {nodeType: 1, style: {display: 'block', visibility: 'visible', opacity: '0'}}})};
    for (const [label, field] of Object.entries(cases)) {
        const frame = cardFrame([field]);
        frame.see(field);
        await frame.flush();
        assert.equal(field.value, '', label);
        assert.equal(asked(frame), 0, label + ': the worker is not even asked');
    }
    const offscreen = cardInput({autocomplete: 'cc-number'});
    const off = cardFrame([offscreen]);
    off.see(offscreen, {isIntersecting: false});
    await off.flush();
    assert.equal(offscreen.value, '', 'off screen');
    const occluded = cardInput({autocomplete: 'cc-number'});
    const covered = cardFrame([occluded]);
    covered.see(occluded, {isIntersecting: true, isVisible: false});
    await covered.flush();
    assert.equal(occluded.value, '', 'reported not visible (covered)');
    const background = cardInput({autocomplete: 'cc-number'});
    const tab = cardFrame([background], undefined, {visibility: 'hidden'});
    tab.see(background);
    await tab.flush();
    assert.equal(background.value, '', 'a background tab');
    // A normal field: nothing on load; filled once it is reported on screen.
    const number = cardInput({autocomplete: 'cc-number'});
    const frame = cardFrame([number]);
    await frame.flush();
    assert.equal(number.value, '', 'not filled on load');
    assert.equal(frame.observers[0].options.trackVisibility, true);
    frame.see(number);
    await frame.flush();
    assert.equal(number.value, '4111111111111111');
});

test('fills only empty fields, never re-sets a value, replaces its own stand-in on a session switch, and never clicks or submits', async () => {
    const number = cardInput({autocomplete: 'cc-number'}), cvc = cardInput({autocomplete: 'cc-csc'});
    const other = cardInput({name: 'email'}), expiry = cardInput({autocomplete: 'cc-exp'});
    let values = {ok: true, number: '4111111111111111', cvc: '123'};
    const frame = cardFrame([number, cvc, other, expiry], () => values);
    frame.see(number); frame.see(cvc);
    await frame.flush();
    assert.equal(number.value, '4111111111111111');
    assert.equal(cvc.value, '123');
    assert.deepEqual(number.events, ['input', 'change', 'blur']);
    assert.equal(other.value, '');
    assert.equal(expiry.value, '', 'an expiry is never invented');
    // Asked again (a re-render): the value is already there, so no events and no loop.
    await frame.api.request('auto');
    await frame.api.request('refill');
    assert.equal(number.events.length, 3);
    // The page reformatted the number; a session switch still replaces it (digits compared).
    number.value = '4111 1111 1111 1111';
    values = {ok: true, number: '5555555555554444', cvc: '999'};
    frame.listeners[0]({type: 'awgRefill'}, {id: 'fixture'});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(number.value, '5555555555554444');
    assert.equal(cvc.value, '999');
    // A value someone typed is never touched.
    number.value = '4000000000000002';
    values = {ok: true, number: '6011111111111117', cvc: '888'};
    await frame.api.request('refill');
    assert.equal(number.value, '4000000000000002');
    for (const field of [number, cvc, other, expiry]) { assert.equal(field.clicks, 0); assert.equal(field.focused, undefined); }
});

test('the first typed key or paste replaces the filled stand-in, and the field is then the person’s', async () => {
    const number = cardInput({autocomplete: 'cc-number'});
    let values = {ok: true, number: '4111111111111111'};
    const frame = cardFrame([number], () => values);
    frame.see(number);
    await frame.flush();
    frame.documentListeners.beforeinput({isTrusted: false, target: number, inputType: 'insertText'});
    assert.equal(number.value, '4111111111111111', 'a synthetic event from the page does nothing');
    frame.documentListeners.beforeinput({isTrusted: true, target: number, inputType: 'insertFromPaste'});
    assert.equal(number.value, '', 'cleared so the paste replaces it');
    values = {ok: true, number: '5555555555554444'};
    await frame.api.request('refill');
    await frame.api.request('auto');
    assert.equal(number.value, '', 'never refilled once the person typed');
});

test('a split card number, a disabled field and the Fill now rules', async () => {
    const parts = [1, 2, 3, 4].map(i => cardInput({autocomplete: 'cc-number', maxlength: '4', name: 'cardnumber' + i}));
    assert.deepEqual(plain((await cardFrame(parts).api.request('now')).skipped), ['split']);
    assert.ok(parts.every(p => p.value === ''));
    assert.deepEqual(plain((await cardFrame([cardInput({autocomplete: 'cc-number', maxlength: '4'})]).api.request('now')).skipped), ['split']);
    const disabled = cardInput({autocomplete: 'cc-number'}, {disabled: true});
    assert.equal(await cardFrame([disabled]).api.request('now'), null);
    // Fill now needs no on-screen report, but still the computed style and size.
    const number = cardInput({autocomplete: 'cc-number'});
    const now = cardFrame([number]);
    const answer = await new Promise(resolve => assert.equal(now.listeners[0]({type: 'awgFillNow'}, {id: 'fixture'}, resolve), true));
    assert.deepEqual(plain(answer.filled), ['card number']);
    const empty = cardFrame([cardInput({name: 'email'})]);
    assert.equal(empty.listeners[0]({type: 'awgFillNow'}, {id: 'fixture'}, () => {}), undefined, 'only a card frame answers');
    assert.equal(empty.listeners[0]({type: 'awgFillNow'}, {id: 'someone-else'}, () => {}), undefined);
    const refusedField = cardInput({autocomplete: 'cc-number'});
    const refused = cardFrame([refusedField], () => ({ok: false, reason: 'off'}));
    refused.see(refusedField);
    await refused.flush();
    assert.equal(refusedField.value, '');
});

test('the top page reports a person’s first interaction; a card frame does not', async () => {
    const top = cardFrame([], undefined, {top: true});
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(plain(top.sent.filter(m => m.type === 'awgActivation')), [{type: 'awgActivation', active: false}]);
    top.windowListeners.pointerdown({isTrusted: false});
    assert.equal(top.sent.filter(m => m.type === 'awgActivation').length, 1, 'a synthetic click counts for nothing');
    top.windowListeners.pointerdown({isTrusted: true});
    assert.deepEqual(plain(top.sent.at(-1)), {type: 'awgActivation', active: true});
    const frame = cardFrame([]);
    assert.equal(frame.sent.filter(m => m.type === 'awgActivation').length, 0);
});

function contentSender(url = 'https://pay.invalid/hosted/card.html', tab = 7, frameId = 3) { return {id: 'fixture', tab: {id: tab}, url, frameId}; }
const toWorker = (f, message, sender) => new Promise(resolve => {
    const answered = f.chrome.runtime.onMessage.listeners.at(-1)(message, sender, resolve);
    if (answered !== true) resolve(undefined);
});
const askValues = (f, sender = contentSender(), reason = 'auto') => toWorker(f, {type: 'awgCardValues', reason}, sender);
const activate = (f, tab = 7) => toWorker(f, {type: 'awgActivation', active: true}, contentSender('https://shop.invalid/checkout', tab, 0));
const details = (tokens, state = 'active') => ({sessionId: 'RSFIRST', tokens, settings: {state}});
const cardTokens = [{format: 'card_number', value: '4111111111111111'}, {format: 'card_cvc', value: '123'}];

test('the worker answers only its own content scripts, only when on, routed, activated and for an active card session', async () => {
    const off = await fixture();
    assert.deepEqual(plain(await askValues(off)), {ok: false, reason: 'off'}, 'default from CATALOG: absent means off');
    const f = await fixture(undefined, false, {}, false, false, false, false, false, true);
    f.respond('/sessions/RSFIRST/details', details(cardTokens));
    assert.deepEqual(plain(await askValues(f)), {ok: false, reason: 'inactive'}, 'no fill before a person used the page');
    await toWorker(f, {type: 'awgActivation', active: true}, contentSender());  // A card frame cannot vouch for the tab.
    assert.deepEqual(plain(await askValues(f)), {ok: false, reason: 'inactive'});
    await activate(f);
    assert.deepEqual(plain(await askValues(f)), {ok: true, number: '4111111111111111', cvc: '123'});
    assert.deepEqual(plain(await askValues(f, contentSender(undefined, 8))), {ok: false, reason: 'inactive'}, 'per tab');
    assert.equal(await askValues(f, {id: 'fixture', url: 'https://pay.invalid/'}), undefined, 'not a tab: no answer');
    assert.equal(await askValues(f, {id: 'fixture', tab: {id: 1}, url: 'chrome-extension://other/page.html'}), undefined);
    assert.equal(await askValues(f, {id: 'someone-else', tab: {id: 1}, url: 'https://pay.invalid/'}), undefined);
    await f.message({type: 'setMode', mode: 'direct'});
    assert.deepEqual(plain(await askValues(f)), {ok: false, reason: 'not-routed'});
    const text = await fixture(undefined, false, {}, false, false, false, false, false, true);
    text.respond('/sessions/RSFIRST/details', details([{format: 'text', value: 'synthetic'}]));
    await activate(text);
    assert.deepEqual(plain(await askValues(text)), {ok: false, reason: 'no-card'}, 'a text session has no card');
    const revoked = await fixture(undefined, false, {}, false, false, false, false, false, true);
    revoked.respond('/sessions/RSFIRST/details', details(cardTokens, 'revoked'));
    await activate(revoked);
    assert.deepEqual(plain(await askValues(revoked)), {ok: false, reason: 'no-card'});
    const expired = await fixture(undefined, false, {selectedSession: {...initial, expiresAt: '2000-01-01T00:00:00Z'}}, false, false, false, false, false, true);
    assert.deepEqual(plain(await askValues(expired)), {ok: false, reason: 'no-session'});
});

test('an unreachable helper is asked once per half minute, not by every frame', async () => {
    const f = await fixture(undefined, false, {}, false, false, false, false, false, true);
    await activate(f);
    f.failFetch();
    const reads = () => f.fetched.filter(r => r.url.endsWith('/details')).length;
    assert.deepEqual(plain(await askValues(f)), {ok: false, reason: 'unavailable'});
    const after = reads();
    assert.deepEqual(plain(await askValues(f)), {ok: false, reason: 'unavailable'});
    assert.deepEqual(plain(await askValues(f, contentSender('https://pay.invalid/other'))), {ok: false, reason: 'unavailable'});
    assert.equal(reads(), after, 'the failure is cached');
});

test('the toggle defaults from CATALOG.cardAutofill and wins after a restart; Fill card targets only the last-used web tab', async () => {
    const f = await fixture(undefined, false, {}, false, false, false, false, false, true);
    assert.equal((await f.message({type: 'getState'})).cardAutofill, true);
    const sentTo = [];
    let reply = {found: true, filled: ['card number', 'security code'], skipped: [], host: 'pay.invalid'};
    f.chrome.tabs = {query: async () => [{id: 1, url: 'https://older.invalid/', lastAccessed: 10},
                                         {id: 2, url: 'https://shop.invalid/checkout', lastAccessed: 20},
                                         {id: 3, url: 'chrome-extension://fixture/popup.html', lastAccessed: 30}],
        sendMessage: async (id, message) => { sentTo.push([id, message.type]); return message.type === 'awgFillNow' ? reply : undefined; }};
    const off = await f.message({type: 'setCardAutofill', enabled: false});
    assert.equal(off.fillResult.line, 'Automatic fill is off.');
    const g = await fixture(undefined, false, structuredClone(f.storage), false, false, false, false, false, true);
    assert.equal((await g.message({type: 'getState'})).cardAutofill, false, 'the stored toggle wins over the default');
    sentTo.length = 0;
    const filled = await f.message({type: 'fillCard'});
    assert.equal(filled.fillResult.line, 'Filled the card number and security code on pay.invalid.');
    assert.deepEqual(sentTo, [[2, 'awgFillNow']], 'only the last-used web tab, never the panel or older tabs');
    // The explicit fill answers that tab even with automatic fill off and no interaction; other tabs are refused.
    f.respond('/sessions/RSFIRST/details', details(cardTokens));
    assert.equal((await askValues(f, contentSender(undefined, 2), 'now')).ok, true);
    assert.deepEqual(plain(await askValues(f, contentSender(undefined, 1), 'now')), {ok: false, reason: 'expired'});
    reply = undefined;
    assert.equal((await f.message({type: 'fillCard'})).fillResult.line, 'No card field found on shop.invalid.');
});

test('a card frame refused before the first interaction is filled once the person uses the page', async () => {
    const number = cardInput({autocomplete: 'cc-number'});
    let active = false;
    const frame = cardFrame([number], () => active ? {ok: true, number: '4111111111111111'} : {ok: false, reason: 'inactive'});
    frame.see(number);
    await frame.flush();
    assert.equal(number.value, '');
    active = true;
    frame.listeners[0]({type: 'awgActivated'}, {id: 'fixture'});
    await frame.flush();
    assert.equal(number.value, '4111111111111111');
    const f = await fixture(undefined, false, {}, false, false, false, false, false, true);
    const told = [];
    f.chrome.tabs = {query: async () => [], sendMessage: async (id, message) => { told.push([id, message.type]); }};
    await activate(f);
    await activate(f);
    assert.deepEqual(told, [[7, 'awgActivated']], 'told once, on the first interaction');
});
