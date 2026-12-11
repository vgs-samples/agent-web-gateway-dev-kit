// Fills the selected session's stand-in card into checkout card fields, in every frame of http(s) pages.
// The values come only from the extension's worker, which answers only for the selected, active card session.
// This script never clicks, submits, synthesizes keys, moves focus or touches a field that is not a card field.
//
// Automatic fill is for a field a person can see: computed style shown, opaque, at least 10x10 px, the document
// visible, the field on screen (IntersectionObserver with the implicit root, which in a cross-origin frame also
// accounts for the ancestors' clipping; trackVisibility's isVisible when the browser reports it), and only after
// the person has interacted with the top-level page (the worker learns that from the top frame). "Fill card",
// which a person pressed, needs only the computed style and size.
(() => {
    if (globalThis.awgFillCard) return;
    const AUTOCOMPLETE = {'cc-number': 'card_number', 'cc-csc': 'card_cvc', 'cc-exp': 'card_expiry', 'cc-exp-month': 'card_expiry',
        'cc-exp-year': 'card_expiry', 'cc-name': 'card_holder', 'cc-given-name': 'card_holder', 'cc-family-name': 'card_holder'};
    // The same markers as checkout_profile.classify_field, checked in this order.
    const MARKERS = [
        ['card_holder', ['cardholder', 'nameoncard', 'holdername', 'ccname', 'cardname', 'holdersname']],
        ['card_cvc', ['cvc', 'cvv', 'csc', 'cvn', 'securitycode', 'cardcode', 'verificationcode', 'cardverification']],
        ['card_expiry', ['expiry', 'expiration', 'expdate', 'expirydate', 'ccexp', 'cardexp', 'mmyy', 'mmyyyy', 'validthru',
            'expmonth', 'expyear', 'expirationmonth', 'expirationyear']],
        ['card_number', ['cardnumber', 'ccnumber', 'ccnum', 'cardnum', 'creditcard', 'cardno', 'numberoncard', 'primaryaccountnumber']]];
    const SKIP_TYPES = new Set(['hidden', 'submit', 'button', 'checkbox', 'radio', 'image', 'reset', 'file', 'email', 'search',
        'url', 'password', 'color', 'range', 'date']);
    const compact = text => String(text || '').toLowerCase().replace(/[^a-z0-9]/g, '');
    const digits = value => String(value || '').replace(/\D/g, '');
    const own = new WeakMap();        // field -> the digits this script put there
    const userOwned = new WeakSet();  // fields a person (or an agent) typed into: never refilled automatically
    const onScreen = new WeakSet();   // fields the IntersectionObserver reported visible
    const observed = new WeakSet();

    function classify(el) {
        if (!el || String(el.tagName || '').toLowerCase() !== 'input') return null;
        if (SKIP_TYPES.has(String(el.getAttribute('type') || '').toLowerCase())) return null;
        for (const token of String(el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/))
            if (AUTOCOMPLETE[token]) return AUTOCOMPLETE[token];
        const texts = ['name', 'id', 'placeholder', 'aria-label'].map(name => el.getAttribute(name));
        for (const attr of Array.from(el.attributes || [])) if (String(attr.name).startsWith('data-')) texts.push(attr.name.slice(5), attr.value);
        const values = texts.filter(Boolean).map(compact);
        for (const [role, markers] of MARKERS) if (values.some(v => markers.some(m => v.includes(m)))) return role;
        if (values.some(v => /^(card)?pan$/.test(v))) return 'card_number';
        if (/^\s*\d{4}([ -]?)\d{4}\1\d{4}\1\d{1,7}\s*$/.test(el.getAttribute('placeholder') || '')) return 'card_number';
        return null;
    }

    // Shown by its computed style, opaque, and at least 10x10 px: the rule for both kinds of fill.
    function shown(el) {
        if (el.disabled || el.readOnly) return false;
        const box = el.getBoundingClientRect?.();
        if (!box || box.width < 10 || box.height < 10) return false;
        for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
            const style = globalThis.getComputedStyle?.(node);
            if (!style) return false;
            if (style.display === 'none' || (node === el && style.visibility !== 'visible') || Number(style.opacity) === 0) return false;
        }
        return true;
    }
    // Automatic fill also needs the document visible and the IntersectionObserver's word that the field is on screen.
    const seen = el => shown(el) && document.visibilityState === 'visible' && onScreen.has(el);

    function scan(rule) {
        const fields = {card_number: [], card_cvc: []};
        for (const el of Array.from(document.querySelectorAll('input'))) {
            const role = classify(el);
            if (!fields[role]) continue;
            watch(el);
            if (rule(el)) fields[role].push(el);
        }
        return fields;
    }

    let io = null;
    function watch(el) {
        if (observed.has(el) || typeof globalThis.IntersectionObserver !== 'function') return;
        if (!io) {
            const options = {threshold: 0.5, trackVisibility: true, delay: 100};
            io = new globalThis.IntersectionObserver(entries => {
                let changed = false;
                for (const entry of entries) {
                    // isVisible is reported only with trackVisibility support; when it is, it must be true.
                    const visible = entry.isIntersecting && entry.isVisible !== false;
                    if (visible && !onScreen.has(entry.target)) { onScreen.add(entry.target); changed = true; }
                    if (!visible) onScreen.delete(entry.target);
                }
                if (changed) schedule();  // Fill when the field becomes visible, not on load.
            }, options);
        }
        observed.add(el);
        io.observe(el);
    }

    function setValue(el, value) {
        if (el.value === value) return;  // Never set what is already there: no events, no re-render loop.
        const proto = globalThis.HTMLInputElement?.prototype;
        const setter = proto && el instanceof globalThis.HTMLInputElement ? Object.getOwnPropertyDescriptor(proto, 'value')?.set : null;
        if (setter) setter.call(el, value); else el.value = value;  // The native setter: framework-controlled inputs see it.
        for (const type of ['input', 'change', 'blur']) el.dispatchEvent(new Event(type, {bubbles: type !== 'blur'}));
        own.set(el, digits(value));
    }
    // Ours: still holding (as digits, so a reformatted value counts) what this script put there.
    const ours = el => own.has(el) && digits(el.value) === own.get(el);
    // Automatic: only an empty field. Refill (new session): also our own field when the stand-in changed.
    const fillable = (el, value, refill) => !userOwned.has(el) && (!el.value || (refill && ours(el) && digits(el.value) !== digits(value)));

    function fill(values, rule = seen, refill = false) {
        const fields = scan(rule);
        const filled = [], skipped = [];
        // A card number split across several inputs is left alone.
        const numbers = fields.card_number;
        const split = numbers.length > 1 || numbers.some(el => { const max = Number(el.getAttribute('maxlength')); return max > 0 && max < 12; });
        if (numbers.length && split) skipped.push('split');
        else if (numbers.length && values.number && fillable(numbers[0], values.number, refill)) { setValue(numbers[0], values.number); filled.push('card number'); }
        const cvcs = fields.card_cvc;
        if (cvcs.length === 1 && values.cvc && fillable(cvcs[0], values.cvc, refill)) { setValue(cvcs[0], values.cvc); filled.push('security code'); }
        return {found: numbers.length + cvcs.length > 0, filled, skipped, host: location.hostname};
    }

    // A person (or an agent) typing or pasting into a field that still holds our stand-in replaces it rather than
    // appending to it; the field is theirs from then on. No key events are synthesized.
    document.addEventListener('beforeinput', event => {
        const el = event.target;
        if (!event.isTrusted || !ours(el) || !String(event.inputType || '').startsWith('insert')) return;
        const proto = globalThis.HTMLInputElement?.prototype;
        const setter = proto && el instanceof globalThis.HTMLInputElement ? Object.getOwnPropertyDescriptor(proto, 'value')?.set : null;
        if (setter) setter.call(el, ''); else el.value = '';
        own.delete(el);
        userOwned.add(el);
    }, true);

    let autoOff = false, pauseUntil = 0, lastAsk = 0, timer = null;
    async function request(reason) {
        const refill = reason === 'refill';
        const rule = reason === 'now' ? shown : seen;
        const fields = scan(rule);
        if (!fields.card_number.length && !fields.card_cvc.length) return null;  // No usable card field: stay silent.
        let answer;
        try { answer = await chrome.runtime.sendMessage({type: 'awgCardValues', reason: reason === 'now' ? 'now' : 'auto'}); }
        catch (_) { return null; }
        if (!answer?.ok) {
            if (answer?.reason === 'off') autoOff = true;
            // Helper unreachable, not routed or no session: stop asking for a while.
            if (['unavailable', 'no-helper', 'not-routed', 'no-session', 'inactive'].includes(answer?.reason)) pauseUntil = Date.now() + 30000;
            return {found: true, filled: [], skipped: [], host: location.hostname, refused: answer?.reason || 'unavailable'};
        }
        const result = fill(answer, rule, refill);
        if (result.filled.length || result.skipped.length) chrome.runtime.sendMessage({type: 'awgFillReport', result}).catch?.(() => {});
        return result;
    }
    function schedule(reason = 'auto') {
        if (autoOff || timer || Date.now() < pauseUntil) return;
        timer = setTimeout(() => {
            timer = null;
            if (Date.now() - lastAsk < 2000) return schedule(reason);
            lastAsk = Date.now();
            request(reason);
        }, 500);
    }
    chrome.runtime.onMessage.addListener((message, sender, respond) => {
        if (sender.id !== chrome.runtime.id) return;
        if (message?.type === 'awgRefill') { autoOff = false; pauseUntil = 0; request('refill'); return; }
        // The person just used this tab's page: a visible empty card field can be filled now.
        if (message?.type === 'awgActivated') { pauseUntil = 0; schedule(); return; }
        if (message?.type !== 'awgFillNow') return;
        const fields = scan(shown);
        if (!fields.card_number.length && !fields.card_cvc.length) return;  // Only a frame with card fields answers.
        request('now').then(result => respond(result || {found: false}));
        return true;
    });

    // The top-level page tells the worker whether a person has interacted with it (sticky user activation). A card
    // frame inside it has usually not been clicked itself, so automatic fill asks the worker about the top page.
    if (globalThis.top === globalThis) {
        const report = active => chrome.runtime.sendMessage({type: 'awgActivation', active}).catch?.(() => {});
        report(!!globalThis.navigator?.userActivation?.hasBeenActive);
        const activated = event => { if (event.isTrusted) { report(true); for (const t of ['pointerdown', 'keydown']) removeEventListener(t, activated, true); } };
        for (const t of ['pointerdown', 'keydown']) addEventListener(t, activated, true);
    }
    // Card fields that appear later (single-page checkouts, frames that load late) are watched for visibility.
    try { new MutationObserver(() => { scan(() => false); schedule(); }).observe(document.documentElement || document, {childList: true, subtree: true}); } catch (_) {}
    scan(() => false);  // Start watching the fields present now; nothing is filled before they are seen.
    globalThis.awgFillCard = {classify, scan, fill, request, shown, seen};
})();
