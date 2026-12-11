// Recording is owned by the local helper, so closing this panel does not stop it.

// Plain-words text for an adapt result. Pure: returns {lines, items, notes}. A deployment is never described as a
// verified adapter or an accepted payment.
globalThis.adaptText = (() => {
    const list = values => [...new Set((values || []).filter(v => typeof v === "string" && v))].join(", ");
    const roleName = {card_number: "card number", card_cvc: "security code", card_expiry: "expiry", card_holder: "card holder"};
    const STANDIN = "Type the session’s stand-in card into the card form while recording, then try again.";
    const ENCRYPTS = "This frame encrypts the card in the browser. An encrypt function has to be written for this provider.";
    const UNPROVEN = "Deployment does not show that the gateway or the merchant accepts the card. Test it through the new session.";
    function styleLine(summary) {
        const hosts = list((summary.cardRequests || []).map(r => r.host)) || list(summary.session?.allowedHosts) || "the payment host";
        if (summary.style === "default-swap") return `The card frame posts plain card fields to ${hosts}. No function is needed; the host must be allowed for the session.`;
        if (summary.style === "reveal") {
            const where = (summary.cardRequests || []).map(r => {
                const fields = list((r.fields || []).map(f => `${roleName[f.role] || f.role} at ${f.path || "the body"} (${f.form || "?"})`));
                return `${r.method || ""} ${r.host || ""}${r.pathPattern || ""}: ${fields}`.trim();
            });
            return `The checkout sends the card to ${hosts} in a shape the default replacement may not cover. The generated function reveals ${where.join("; ") || "the card fields"}.`;
        }
        if (summary.style === "encrypt-capture") return ENCRYPTS;
        if (summary.style === "no-card-traffic") return STANDIN;
        return "The recording could not be classified.";
    }
    function manual(summary) {
        const lines = [styleLine(summary)], items = [], notes = [];
        lines.push(`Confidence: ${summary.confidence || "unknown"}. Provider: ${summary.provider || "not recognized"}.`);
        for (const frame of summary.cardFrames || [])
            items.push(`Card fields (${list((frame.roles || []).map(r => roleName[r] || r)) || "none"}) in ${frame.crossOrigin ? "a cross-origin frame from " : ""}${frame.origin || "the page"}`);
        const plan = summary.plan || {};
        for (const host of plan.destinations || []) items.push(`Destination ${host} (guarded)`);
        for (const f of plan.functions || []) items.push(`Function ${f.file} · SHA-256 ${String(f.sha256 || "").slice(0, 12)}…`);
        if (plan.adapter) items.push(`Adapter ${plan.adapter}`);
        for (const b of plan.bindings || []) items.push(`Binding ${b.when?.method || "any method"} ${b.when?.host || ""}${b.when?.path || ""}`);
        if (summary.session?.allowedHosts?.length)
            items.push(`New session: ${summary.session.adapter ? "adapter " + summary.session.adapter + ", " : ""}allowed hosts ${list(summary.session.allowedHosts)}`);
        if (summary.edited) lines.push("This draft has local edits made outside the panel, for example by the assistant. A deployment uses the files as they are now.");
        for (const w of summary.warnings || []) notes.push(w);
        for (const u of summary.unresolved || []) notes.push("To do: " + u);
        for (const l of summary.limits || []) notes.push(l);
        return {lines, items, notes};
    }
    // What VGS did on the adapted session, when the helper reports it (sessionCounts: {reveals, refusals} | null).
    function sessionCounts(result) {
        const counts = result?.sessionCounts;
        if (!counts || typeof counts !== "object") return [];
        const reveals = Math.max(0, Number(counts.reveals) || 0), refusals = Math.max(0, Number(counts.refusals) || 0);
        const s = n => n === 1 ? "" : "s";
        const out = [];
        if (reveals) out.push(`VGS revealed the card on ${reveals} request${s(reveals)} in this session.`);
        if (refusals) out.push(`VGS refused ${refusals} request${s(refusals)} in this session.`);
        if (!reveals && !refusals) out.push("No reveal in this session yet. New bindings can take up to two minutes to reach the proxy.");
        return out;
    }
    function automatic(result, selection) {
        const text = automaticBase(result, selection);
        return {...text, lines: [...text.lines, ...sessionCounts(result)]};
    }
    function automaticBase(result, selection) {
        const status = result?.status;
        const hosts = list(result?.session?.allowedHosts);
        if (status === "checking") return {lines: [result.message || "Checking the recording for card traffic…"], items: [], notes: []};
        if (status === "adapted") {
            const lines = [result.adapter?.existing
                ? `Adapted ${hosts || "this checkout"}: ${(result.adapter.name || result.adapter.id) ? "the adapter " + (result.adapter.name || result.adapter.id) : "an adapter"} that already existed for this checkout is used. Nothing new was deployed.`
                : result.adapter?.name ? `Adapted ${hosts || "this checkout"}: adapter ${result.adapter.name} is deployed to Sandbox${result.bindingsEnabled ? " with its bindings enabled" : ""}.`
                : `Adapted ${hosts || "this checkout"}: a fresh session allows ${hosts || "the payment host"}.`];
            const sid = result.session?.id;
            if (sid && selection?.status === "relaunch") lines.push(`This cloud browser is restarting on the new session ${sid}. Open the new live-view link printed in the terminal, go back to the checkout and enter the new session’s stand-in card.`);
            else if (sid && selection?.status === "selected") lines.push(`Session ${sid} is now selected. Reload the checkout and enter this session’s stand-in card again; stand-ins belong to one session.`);
            else if (sid && ["failed", "handled"].includes(selection?.status)) lines.push(`Select session ${sid} in Browser Settings, then reload the checkout and enter that session’s stand-in card.`);
            else if (sid) lines.push(`Selecting session ${sid}…`);
            lines.push(UNPROVEN);
            return {lines, items: [], notes: []};
        }
        if (status === "deployed-no-session") {
            const name = result.adapter?.name || result.adapter?.id;
            const listed = hosts || list(result.allowedHosts) || "the checkout’s card hosts";
            // adapter is null when only the card hosts were set up (no function needed).
            return {lines: [`${name ? "Adapter " + name + " is deployed" : "The card hosts are set up"} in Sandbox, but the new session could not be created automatically.`,
                `In Browser Settings, create a session with ${name ? "adapter " + name + " and " : ""}allowed hosts ${listed}. Then reload the checkout and enter that session’s stand-in card.`,
                ...(result.message ? [result.message] : []), UNPROVEN], items: [], notes: []};
        }
        if (status === "needs-function") return {lines: ["This frame encrypts the card in the browser. The coding assistant connected over MCP can finish the encrypt function."],
            items: [], notes: (result.unresolved || []).map(u => "To do: " + (typeof u === "string" ? u : u?.what || "")).filter(u => u !== "To do: ")};
        if (status === "needs-review") return {lines: ["Card data was seen, but automatic mode leaves this checkout to you. Nothing was deployed.",
                ...(result.message ? [result.message] : []),
                "After saving the recording, use Adapt to this checkout to review the draft and deploy it from there."],
            items: [], notes: (result.unresolved || []).map(u => "To do: " + (typeof u === "string" ? u : u?.what || "")).filter(u => u !== "To do: ")};
        if (status === "deploy-stopped") return {lines: ["A deployment attempt stopped and was not retried.", ...(result.message ? [result.message] : []),
                "Check Agent Web Gateway Config before deploying again."], items: [], notes: []};
        // A card was sent that is not this session's stand-in: show the helper's explanation (it names the hosts).
        if (status === "no-card-traffic" && Array.isArray(result.cardLikeHosts) && result.cardLikeHosts.length && result.message)
            return {lines: [result.message], items: [], notes: []};
        if (status === "no-card-traffic") return {lines: [STANDIN], items: [], notes: []};
        // Not final: the number and security code can travel separately. No action is offered.
        if (status === "waiting") return {lines: [result.message || "Card traffic seen; waiting for the rest of the card before adapting."], items: [], notes: []};
        // Good news, not an error: the checkout is already covered.
        if (status === "unchanged") return {lines: ["Ready: " + (result.message || "this checkout already has an adapter. Nothing was changed.")], items: [], notes: []};
        if (status === "unconfirmed") return {lines: ["The deployment was not confirmed. Check Agent Web Gateway Config before trying again.", ...(result.message ? [result.message] : [])], items: [], notes: []};
        return {lines: [result?.message || "Automatic adaptation could not complete. The recording is unaffected."], items: [], notes: []};
    }
    function deployed(job, summary) {
        if (!job) return null;
        if (job.status === "running") return {lines: ["Deploying to Sandbox…"], items: [], notes: []};
        if (job.status === "failed") {
            const lines = [job.error || "The deployment did not finish."];
            // The draft changed between review and deploy: nothing was deployed; review it again.
            if (/changed after it was shown/i.test(job.error || "")) lines.push("Use Adapt to this checkout to review the current draft, then deploy again.");
            return {lines, items: [], notes: []};
        }
        const result = job.result || {};
        const adapter = result.adapter || {};
        const session = result.session || {};
        const hosts = list(session.allowed_hosts || session.allowedHosts || summary?.session?.allowedHosts);
        const name = adapter.name || session.adapter || summary?.plan?.adapter;
        const lines = [name ? `Deployed adapter ${name}${adapter.id ? " (" + adapter.id + ")" : ""} to Sandbox.` : "Deployed to Sandbox."];
        lines.push(`Next: create a fresh session${name ? " with adapter " + name : ""}${hosts ? " and allowed hosts " + hosts : ""}. A running session’s adapter and hosts are fixed. `
            + (summary?.relaunch ? "This cloud browser cannot switch sessions: start the cloud browser again from the terminal with the new session."
                                 : "In Browser Settings, choose Create session and select them there."));
        if (result.bindingsEnabled === false) lines.push("The bindings are disabled. Enable them in Agent Web Gateway Config when you are ready.");
        lines.push(UNPROVEN);
        return {lines, items: [], notes: (result.unresolved || []).map(u => "To do: " + (typeof u === "string" ? u : u?.what || ""))};
    }
    // Only the card hosts need VGS; the session PAC sends just those through it. Offered, never switched automatically.
    function cardHosts(summary, result) {
        if (summary && ["default-swap", "reveal"].includes(summary.style))
            return list((summary.cardRequests || []).map(r => r.host)) || list(summary.session?.allowedHosts);
        if (result && ["adapted", "deployed-no-session", "unchanged"].includes(result.status))
            return list(result.session?.allowedHosts) || list(result.allowedHosts);
        return "";
    }
    function pac(hosts, state) {
        if (!hosts || state?.mode === "pac" || !(state?.availableModes || []).includes("pac")) return null;
        return `Only ${hosts} ${hosts.includes(",") ? "need" : "needs"} to go through VGS. The rest of the site can load directly or through the egress proxy: the session PAC route does that.`;
    }
    return {manual, automatic, deployed, cardHosts, pac, STANDIN, ENCRYPTS, UNPROVEN};
})();

(() => {
    const get = id => document.getElementById(id);
    let knownTabs = '';
    let adaptSummary = null, adaptJob = null, adaptBusy = false, deployPolling = false;
    function fill(container, text) {
        container.replaceChildren();
        if (!text) { container.hidden = true; return; }
        for (const line of text.lines) { const p = document.createElement('p'); p.textContent = line; container.append(p); }
        for (const [values, className] of [[text.items, 'adapt-lines'], [text.notes, 'adapt-lines private-note']]) {
            if (!values.length) continue;
            const ul = document.createElement('ul'); ul.className = className;
            for (const value of values) { const li = document.createElement('li'); li.textContent = value; ul.append(li); }
            container.append(ul);
        }
        container.hidden = false;
    }
    // The recording Adapt works on: the saved one, or in follow mode the last capture saved with card traffic.
    const adaptTarget = capture => {
        const id = capture.state === 'saved' ? capture.captureId : capture.lastSaved?.captureId;
        return /^CAP[a-f0-9]{32}$/.test(id || '') ? id : null;
    };
    // The result to show: the current capture's, unless it is still pending and an earlier final result exists.
    const shownAdapt = capture => capture.adapt && !['no-card-traffic', 'waiting', 'checking'].includes(capture.adapt.status)
        ? capture.adapt : (capture.lastAdapt || capture.adapt);
    // One line above every view while follow mode is on, so the default is visible without opening Recording.
    function renderBanner(capture, busy) {
        const mode = capture.followMode;
        get('adapt-banner').hidden = !mode;
        if (!mode) return;
        // "Watching" only while a follow recording is attached to at least one web page; otherwise say why not.
        const watching = capture.follow && capture.state === 'recording';
        get('adapt-banner-text').textContent = mode.paused
            ? 'Automatic adaptation is paused: this browser is not being watched for checkouts.'
            : !watching
                ? 'Automatic adaptation is on, but not watching yet' + (mode.reason ? ': ' + mode.reason : '.')
                : capture.pages === 0
                    ? 'Automatic adaptation is on, but no web page is open in this browser yet.'
                    : 'Automatic adaptation is on: watching this browser for checkouts. Anything it deploys goes to the Sandbox tenant; nothing is submitted.';
        // Latest: the current recording's check (no card traffic, waiting, failed …), else the last final result.
        const current = capture.adapt && capture.adapt.status !== 'checking' ? capture.adapt : null;
        const shown = current || capture.lastAdapt;
        const latest = shown ? globalThis.adaptText.automatic(shown, capture.adaptSelection).lines[0] : '';
        get('adapt-banner-result').hidden = !latest;
        get('adapt-banner-result').textContent = latest ? 'Latest: ' + latest : '';
        get('adapt-banner-pause').hidden = !!mode.paused;
        get('adapt-banner-resume').hidden = !mode.paused;
        get('adapt-banner-pause').disabled = get('adapt-banner-resume').disabled = busy;
    }
    function renderFollow(capture, busy) {
        renderBanner(capture, busy);
        const mode = capture.followMode;
        get('follow-mode').hidden = !mode;
        if (!mode) return;
        get('follow-text').textContent = mode.paused
            ? 'Watching is paused. Nothing is recorded until you resume. While paused you can run a single-tab test.'
            : 'Watching every tab in this browser for checkouts. A capture without card traffic is never saved; one with card traffic is kept for review.'
              + (mode.reason ? ' ' + mode.reason : '');
        get('follow-pause').hidden = !!mode.paused;
        get('follow-resume').hidden = !mode.paused;
        get('follow-pause').disabled = get('follow-resume').disabled = busy;
    }
    function renderAdapt(capture, busy, state) {
        get('auto-adapt-indicator').hidden = !capture.autoAdapt;
        renderFollow(capture, busy);
        const target = adaptTarget(capture);
        if (adaptSummary && adaptSummary.captureId !== target) { adaptSummary = null; adaptJob = null; }
        const shown = shownAdapt(capture);
        const auto = capture.autoAdapt && shown ? globalThis.adaptText.automatic(shown, capture.adaptSelection) : null;
        fill(get('adapt-auto'), auto);
        get('adapt-checkout').disabled = busy || adaptBusy || !target;
        fill(get('adapt-result'), adaptSummary ? globalThis.adaptText.manual(adaptSummary) : null);
        const canDeploy = !!adaptSummary?.deployEnabled && adaptSummary.style !== 'encrypt-capture';
        const deployed = adaptJob && adaptJob.status !== 'failed';
        // A draft that changed after review must be reviewed again (Adapt) before another deploy is offered.
        const stale = adaptJob?.status === 'failed' && /changed after it was shown/i.test(adaptJob.error || '');
        get('adapt-deploy').hidden = !canDeploy || !!deployed || stale;
        get('adapt-deploy-button').disabled = busy || adaptBusy || !!deployed;
        const reason = adaptSummary && !canDeploy && adaptSummary.style !== 'no-card-traffic' ? adaptSummary.deployReason : null;
        get('adapt-deploy-reason').hidden = !reason;
        get('adapt-deploy-reason').textContent = reason || '';
        fill(get('adapt-deployed'), globalThis.adaptText.deployed(adaptJob, adaptSummary));
        const hosts = globalThis.adaptText.cardHosts(adaptSummary, capture.autoAdapt ? shown : null);
        const pacLine = globalThis.adaptText.pac(hosts, state);
        get('adapt-pac').hidden = !pacLine;
        get('adapt-pac-text').textContent = pacLine || '';
        get('adapt-use-pac').disabled = busy || !state?.canControl;
    }
    globalThis.renderTestRecording = (state, busy) => {
        const capture = state.recording || {};
        // A response's adapt result is taken once; later renders of the same state must not overwrite newer data.
        if (state.adaptResult?.captureId) { adaptSummary = state.adaptResult; adaptJob = null; }
        if (state.adaptDeploy?.requestId) adaptJob = state.adaptDeploy;
        delete state.adaptResult; delete state.adaptDeploy;
        const active = ['starting', 'recording', 'stopping'].includes(capture.state);
        const status = get('test-recording-state');
        status.textContent = {idle:'Ready', starting:'Starting…', recording:'Recording', stopping:'Saving…', saved:'HAR saved', failed:'Recording failed', unknown:'Status unavailable'}[capture.state] || 'Checking…';
        if (capture.setupRequired && !active) status.textContent = 'Browser relaunch needed';
        status.dataset.recording = String(capture.state === 'recording');
        // Follow mode watches every tab: a single-tab test is offered only while watching is paused.
        const watching = capture.followMode && !capture.followMode.paused;
        get('start-test').disabled = busy || active || watching || !state.catalogAvailable || !['idle','saved','failed'].includes(capture.state) || !!capture.setupRequired;
        get('stop-test').disabled = busy || capture.state !== 'recording' || !!capture.follow;
        get('refresh-test-tabs').disabled = busy || active;
        get('refresh-recording').disabled = busy;
        get('test-tab').disabled = busy || active;
        get('test-address').disabled = busy || active;
        if (state.recordingTabs && JSON.stringify(state.recordingTabs) !== knownTabs) {
            knownTabs = JSON.stringify(state.recordingTabs);
            const selected = get('test-tab').value;
            get('test-tab').replaceChildren(new Option('New test tab', ''));
            for (const tab of state.recordingTabs) get('test-tab').add(new Option(`${tab.title || 'Untitled'} · ${tab.url}`, tab.tabId));
            if (state.recordingTabs.some(tab => tab.tabId === selected)) get('test-tab').value = selected;
        }
        const detail = [];
        if (capture.captureId) detail.push(`${capture.entries || 0} requests recorded`);
        if (capture.omittedRequests) detail.push(`${capture.omittedRequests} requests omitted at the capture limit`);
        if (capture.bodyErrors) detail.push(`${capture.bodyErrors} ${capture.bodyErrors === 1 ? "body" : "bodies"} unavailable or above the size limit`);
        if (capture.incompleteEntries) detail.push(`${capture.incompleteEntries} incomplete requests`);
        if (capture.checkpointError) detail.push('Local checkpoint save failed');
        get('test-recording-detail').textContent = detail.join(' · ');
        get('test-recording-error').hidden = !(capture.error || capture.setupRequired);
        get('test-recording-error').textContent = capture.error || capture.setupRequired || '';
        get('test-recording-path').hidden = !capture.path;
        get('test-recording-path').textContent = capture.path || '';
        if (get('test-repair-status')) {
            get('test-repair-status').hidden = !capture.repair;
            get('test-repair-status').textContent = capture.repair?.message || '';
        }
        renderAdapt(capture, busy, state);
    };
    function showAdaptError(message) {
        get('adapt-error').hidden = !message;
        get('adapt-error').textContent = message || '';
    }
    async function pollDeploy() {
        if (deployPolling) return;
        deployPolling = true;
        try {
            while (adaptJob?.status === 'running') {
                await new Promise(resolve => setTimeout(resolve, 1500));
                const response = await chrome.runtime.sendMessage({type:'adapterDeployStatus', requestId: adaptJob.requestId}).catch(() => null);
                if (response?.adaptDeploy) adaptJob = response.adaptDeploy;
                else { adaptJob = {...adaptJob, status:'failed', error: response?.error || 'The deployment was not confirmed. Check Agent Web Gateway Config before deploying again.'}; }
                globalThis.renderTestRecording(state, busy);
            }
        } finally { deployPolling = false; }
    }
    get('test-recording-form').addEventListener('submit', event => {
        event.preventDefault();
        const tabId = get('test-tab').value, url = get('test-address').value.trim();
        if (!tabId && !url) { get('test-address').required = true; get('test-address').reportValidity(); return; }
        get('test-address').required = false;
        request({type:'startRecording', options:{requestId:crypto.randomUUID(), tabId:tabId || null, url}});
    });
    get('test-tab').addEventListener('change', () => { get('test-address').required = !get('test-tab').value; });
    get('refresh-test-tabs').addEventListener('click', () => request({type:'recordingTabs'}));
    get('stop-test').addEventListener('click', () => request({type:'stopRecording'}));
    get('refresh-recording').addEventListener('click', () => request({type:'recordingStatus'}));
    get('follow-pause').addEventListener('click', () => request({type:'setFollowPaused', paused:true}));
    get('adapt-banner-pause').addEventListener('click', () => request({type:'setFollowPaused', paused:true}));
    get('adapt-banner-resume').addEventListener('click', () => request({type:'setFollowPaused', paused:false}));
    get('follow-resume').addEventListener('click', () => request({type:'setFollowPaused', paused:false}));
    get('adapt-checkout').addEventListener('click', async () => {
        const captureId = adaptTarget(state.recording || {});
        if (!captureId) return;
        adaptBusy = true; showAdaptError(''); adaptSummary = null; adaptJob = null;
        try {
            const response = await request({type:'adaptRecording', captureId});
            if (response && !response.ok) showAdaptError(response.adaptError || response.error);
        } finally { adaptBusy = false; globalThis.renderTestRecording(state, busy); }
    });
    get('adapt-deploy-button').addEventListener('click', () => {
        if (!adaptSummary?.deployEnabled) return;
        const items = globalThis.adaptText.manual(adaptSummary).items.filter(item => !item.startsWith('Card fields'));
        items.push(get('adapt-enable').checked ? 'The new bindings are enabled.' : 'The new bindings stay disabled.');
        const ul = get('adapt-confirm-list'); ul.replaceChildren();
        for (const item of items) { const li = document.createElement('li'); li.textContent = item; ul.append(li); }
        get('adapt-confirm').showModal();
    });
    // One explicit click; the route is never changed automatically.
    get('adapt-use-pac').addEventListener('click', () => request({type:'setMode', mode:'pac'}));
    get('adapt-confirm-cancel').addEventListener('click', () => get('adapt-confirm').close());
    get('adapt-confirm-deploy').addEventListener('click', async () => {
        get('adapt-confirm').close();
        if (!adaptSummary?.deployEnabled || adaptBusy) return;
        adaptBusy = true; showAdaptError('');
        try {
            const response = await request({type:'deployAdapter', captureId: adaptSummary.captureId, enable: get('adapt-enable').checked,
                requestId: crypto.randomUUID(), ...(adaptSummary.bundleSha256 ? {expected: adaptSummary.bundleSha256} : {})});
            if (response && !response.ok) showAdaptError(response.adaptError || response.error);
        } finally {
            adaptBusy = false;
            globalThis.renderTestRecording(state, busy);
            if (adaptJob?.status === 'running') pollDeploy();
        }
    });
    // Background polling must not enter request()'s global busy/render cycle.
    // That cycle disables selects and rebuilds form controls, interrupting input.
    // With automatic adaptation on, the status is also read while this tab is hidden, so the recorder can attach
    // to the launch tab and the new session can be selected without the panel in front.
    let polling = false;
    setInterval(async () => {
        if ((document.hidden && !state.recording?.autoAdapt) || busy || polling) return;
        polling = true;
        try {
            const response = await chrome.runtime.sendMessage({type:'recordingStatus'});
            if (response?.recording) {
                const switched = response.session?.sessionId && response.session.sessionId !== state.session?.sessionId;
                state.recording = response.recording;
                globalThis.renderTestRecording(state, busy);
                // An automatic adaptation selected a fresh session: redraw the whole panel from the background state.
                if (switched) request({type:'getState'});
            }
        } catch (_) { /* Keep the form usable; explicit Refresh can report connection errors. */ }
        finally { polling = false; }
    }, 2000);
})();
