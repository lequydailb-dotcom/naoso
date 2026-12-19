/* fetch-gop.js: one wrapper around window.fetch that makes the dashboard's reads cheaper and sturdier.

   SHARED READS. Measured when the app opened on 30/10/2026: /settings was asked 9 times, /agents, /skills,
   /workflows and /connect/health twice each, because every part of the dashboard (app.js, console.js, pet.js,
   branding.js, model-picker.js...) fetches what it needs by itself. Behind Cloudflare each request is a full round
   trip, and they compete with the files still loading. Fixing every caller misses some, and new code misses more,
   so the sharing happens in ONE place: a GET to an address on the SHARED list below, made within 1.5 seconds of the
   same GET, gets the same answer (each caller receives its own copy to read). Any write (POST, PUT, PATCH, DELETE)
   forgets everything kept, so a read right after a save sees the new data. Only listed addresses are shared: a
   duplicate read is cheap, and unknown routes (streams, downloads) are never touched.

   RETRIES. A customer once pressed update and the page reloaded while the server (or the Cloudflare tunnel in front
   of it) was still starting; every request got a 502 error page and the interface broke ("The string did not match
   the expected pattern" is what Safari says when it parses an HTML error page as JSON). So for the whole dashboard:
   - a GET to this server that hits a network error or a 502, 503, 504 or 520-530 (Cloudflare's codes for a server it
     cannot reach) is tried again after 0.5, 1, 2, 3 and 4 seconds (about 10 seconds in all) before the caller sees
     the error;
   - a write is never sent again by itself: sending a command twice runs it twice;
   - a 500 is a real code error and is not retried, and neither is a call that handles waiting itself
     (`cache: no-store`, or a `signal`);
   - while a retry is pending, a small "Reconnecting to the server" band shows at the top and hides on the next good
     answer.

   gopDuoc, khoaGop, thuLaiDuoc and maTam are pure functions, so the node tests can run them. */
(() => {
	'use strict';

	const HOLD_MS = 1500;
	const BLANK_BASE = 'http://x';
	// Safe reads to share: small JSON answers without side effects. Also `sessions/<id>/meta`, asked twice on every
	// chat switch (model bar and project chip), and `chat/route` (10/11/2026), asked twice at start by the model bar.
	const SHARED_PATHS =
		/^\/(settings|config|brains|agents|skills|workflows|connect\/health|auth\/status|voice\/ear|voice\/call|plan-limits|chat\/route|sessions\/[^/?]+\/meta)(\?|$)/;

	const readMethod = (init) => {
		const verb = init && init.method ? String(init.method).toUpperCase() : 'GET';
		return verb === 'GET' || verb === 'HEAD' ? verb : '';
	};
	const hasBody = (init) => !!(init && init.body);
	const plainGet = (init) => readMethod(init) === 'GET' && !hasBody(init);
	// The caller insists on a fresh answer.
	const wantsFresh = (init) => !!init && (init.cache === 'no-store' || init.cache === 'reload');
	const ownTimeout = (init) => !!(init && init.signal);

	// `address` as a URL of this page's origin, or null when it does not parse or points elsewhere.
	const localUrl = (address, origin) => {
		let url = null;
		try {
			url = new URL(address, origin || BLANK_BASE);
		} catch (e) {
			return null;
		}
		return origin && url.origin !== new URL(origin).origin ? null : url;
	};
	const pathOf = (url) => url.pathname + url.search;

	// Sharing key of a call, or '' when it is not shared. `address` must be a URL string; a Request object is left
	// alone. A call with its own cancel (AbortController) is not shared, since one side cancelling would cancel the
	// other, and neither is one that asks for the newest answer (no-store, reload).
	const shareKey = (address, init, origin) => {
		if (typeof address !== 'string' || !plainGet(init)) return '';
		const url = ownTimeout(init) || wantsFresh(init) ? null : localUrl(address, origin);
		return url && SHARED_PATHS.test(pathOf(url)) ? pathOf(url) : '';
	};
	const canShare = (address, init, origin) => shareKey(address, init, origin) !== '';

	// ── Answering console pages from the last visit's copy (stale-while-revalidate) ──
	// Console pages used to take seconds to show: over a 250 ms tunnel each spent 0.3 to 1.4 s waiting for the server,
	// on every visit. The reads listed here feed those pages (Skills, Connections, Channels, Settings, Models,
	// Self-learning, Usage, Webhooks...). While a page is first drawn (within EARLY_MS of its visit starting) each of
	// them is answered at once from the copy the previous visit left (at most SWR_MAX_AGE_MS old) while the server is
	// asked again, and console.js redraws the page if the answer differs. Later reads in the same visit (polling, a
	// refresh button) go to the server as before, so nothing lags one step. Every write clears all copies (apart from
	// the bookkeeping posts in NO_CHANGE_POSTS), and so does the end of each chat turn (app.js), since Naota may have
	// just changed a skill, a connection or a setting.
	const COPY_MAX_AGE_MS = 600000;
	const COPY_PATHS = new RegExp(
		'^/(settings|agents|skills|workflows|brains|plugins|tools/optional|packs|logins|share/list|' +
			'webhooks|webhooks/health|connect/(catalog|health)|github/status|messenger/setup|threads/setup|' +
			'(telegram|whatsapp|zalo-bot|discord|slack|lark)/status|claude/status|autostart|domain/status|' +
			'remote-access/status|auth/tokens|learn/(config|metrics|review|log)|auto-learning|backup/status|' +
			'usage/(insights|theo-gio|tong-quan)|runtime/muc|cache-keepwarm)(\\?|$)',
	);
	// Posts that change nothing a page shows: marking a chat read on every switch, error and diagnostics reports.
	const NO_CHANGE_POSTS =
		/^\/(sessions\/[^/?]+\/read|client-errors|diag\/|star-nudge\/check|batch)(\?|$)/;
	const REFRESH_ASKED = /(^|[?&])refresh=(1|true)(&|$)/;
	const REFRESH_OR_NOCACHE = /(^|[?&])(refresh|nocache)=(1|true)(&|$)/i;

	// Key of a read that may come from a kept copy, or ''. Same idea as the sharing key with its own list. An
	// explicit refresh (`refresh=1`, no-store, reload) always reaches the server. A read with its own timeout
	// (AbortController) is fine: a copy answers at once, and without one it still gets its own request and signal.
	const copyKeyOf = (address, init, origin) => {
		if (typeof address !== 'string' || !plainGet(init) || wantsFresh(init)) return '';
		const url = localUrl(address, origin);
		if (!url || REFRESH_ASKED.test(url.search)) return '';
		return COPY_PATHS.test(pathOf(url)) ? pathOf(url) : '';
	};

	// True when this call leaves every kept copy valid: reads, and the bookkeeping posts above.
	const leavesCopies = (address, init, origin) => {
		if (readMethod(init) && !hasBody(init)) return true;
		let pathname = '';
		try {
			const target = typeof address === 'string' ? address : address.url;
			pathname = new URL(target, origin || BLANK_BASE).pathname;
		} catch (e) {
			pathname = '';
		}
		return NO_CHANGE_POSTS.test(pathname);
	};

	// ── Batched reads (performance stage 2) ──
	// Each moment of the app (its start, a console page, a chat switch) makes the same reads every time, but in 3 to
	// 5 waves, because a module only asks once the answer before it has drawn its part. Over a 250 ms tunnel those
	// waves, not the server, were the cost. So each moment is recorded once (the reads it made in its first REC_MS),
	// and the next time it happens they all leave together in ONE request to POST /batch (server/read_batch.py),
	// which streams every answer back as soon as it is ready; the modules' own fetches then find their answer waiting.
	// Reads the server leaves out, or a failed batch, go to the server as before. Only plain reads the server also
	// accepts belong here: keep this list in step with ALLOWED_PATHS in server/read_batch.py
	// (tests/python/test_read_batch.py compares them).
	const BATCH_RE = new RegExp(
		'^/(settings|config|brains|agents|agents/get|agents/unread|agents/jobs/counts|agents/[^/?]+/pulse|' +
			'skills|workflows|plugins|tools/optional|packs|logins|share/list|webhooks|webhooks/health|connect/catalog|' +
			'connect/health|github/status|github/icons|github/session/[^/?]+|coding/session/[^/?]+|messenger/setup|' +
			'threads/setup|(telegram|whatsapp|zalo-bot|discord|slack|lark)/status|claude/status|autostart|domain/status|' +
			'remote-access/status|auth/status|auth/tokens|ui/order|pet/menu|voice/ear|voice/call|vault/check|files/list|' +
			'files/md-hong|graph|projects|sessions|sessions/[0-9a-z]{8,64}|sessions/[0-9a-z]{8,64}/meta|background|chat/route|' +
			'inbox|notifications|notifications/read|resonance/agents|resonance/goals|teams|learn/config|learn/metrics|' +
			'learn/review|learn/log|auto-learning|backup/status|incidents|kanban|loops/log|my-tasks|my-tasks/calendar|' +
			'reminders|schedules/this-machine|tasks/bots|viec/all|watch|channels/accounts|conversations|usage/insights|' +
			'usage/summary|usage/theo-gio|usage/tong-quan|runtime/muc|cache-keepwarm|plan-limits)(\\?[^#]*)?$',
	);
	const BATCH_LIMIT = 40;
	const BATCH_PATH_LIMIT = 600;

	const hasHeaders = (headers) => {
		if (!headers) return false;
		if (Array.isArray(headers) || typeof headers.forEach !== 'function') {
			return Object.keys(headers).length > 0;
		}
		let count = 0;
		headers.forEach(() => count++);
		return count > 0;
	};

	// Path of a read that may travel inside a batch, or ''. A read that sets its own headers is never batched: the
	// batch carries only the caller's cookie and language.
	const batchable = (address, init, origin) => {
		if (typeof address !== 'string' || !plainGet(init) || wantsFresh(init)) return '';
		if (init && hasHeaders(init.headers)) return '';
		const url = localUrl(address, origin);
		if (!url || REFRESH_OR_NOCACHE.test(url.search)) return '';
		const where = pathOf(url);
		return where.length <= BATCH_PATH_LIMIT && BATCH_RE.test(where) ? where : '';
	};

	// A recorded path made reusable: values that belong to this moment (the chat id of a switch) become {name}.
	const templateOf = (path, values) => {
		let template = path;
		const given = values || {};
		for (const name of Object.keys(given)) {
			const value = String(given[name] || '');
			if (value.length >= 6) template = template.split(value).join('{' + name + '}');
		}
		return template;
	};

	// The reverse, filled with this moment's values; '' when a value the template needs is missing.
	const fillTemplate = (template, values) => {
		let complete = true;
		const filled = String(template).replace(/\{([a-z]+)\}/g, (whole, name) => {
			const value = values && values[name];
			if (!value) complete = false;
			return value ? String(value) : whole;
		});
		return complete ? filled : '';
	};

	const RETRY_DELAYS_MS = [500, 1000, 2000, 3000, 4000];

	// Status codes meaning the server could NOT be reached yet (starting, a flaky tunnel), not a fault of the request.
	const unreachable = (status) =>
		[502, 503, 504].indexOf(status) >= 0 || (status >= 520 && status <= 530);

	// May this call be retried by itself: a GET to the Naota server, not a static file, not managing its own waiting.
	const retryable = (address, init, origin) => {
		if (typeof address !== 'string' || !plainGet(init)) return false;
		if (ownTimeout(init) || wantsFresh(init)) return false;
		const url = localUrl(address, origin);
		return (
			!!url && url.pathname.indexOf('/static/') !== 0 && !/stream|events|sse/i.test(url.pathname)
		);
	};

	// A session can expire with the tab open (10/11/2026): chat goes on over the WebSocket opened earlier, but every
	// HTTP call gets 401, so chat images become blank boxes and lists stop loading with no visible sign. A 401 from
	// this server outside /auth/* raises "naota:unauthorized"; app.js then asks /auth/status and offers sign-in.
	const sessionLost = (status, address, origin) => {
		if (status === 401) {
			const target = typeof address === 'string' ? address : (address && address.url) || '';
			const url = localUrl(target, origin);
			return !!url && url.pathname.indexOf('/auth/') !== 0;
		}
		return false;
	};

	const api = {
		khoaGop: shareKey,
		gopDuoc: canShare,
		thuLaiDuoc: retryable,
		maTam: unreachable,
		CHO_THU_LAI: RETRY_DELAYS_MS,
		GIU_MS: HOLD_MS,
		isSessionLost: sessionLost,
		swrKey: copyKeyOf,
		keepsCopies: leavesCopies,
		SWR_MAX_AGE_MS: COPY_MAX_AGE_MS,
		batchPath: batchable,
		toTemplate: templateOf,
		fromTemplate: fillTemplate,
		BATCH_MAX: BATCH_LIMIT,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined' || typeof window.fetch !== 'function') return;

	const realFetch = window.fetch.bind(window);
	const here = () => location.origin;
	let shared = {}; // key -> { since, answer: Promise<Response> }

	// ── The "Reconnecting to the server" band ──
	let waitingRetries = 0;
	let band = null;
	// True while at least one read waits for another try (the band is on screen). The Partners page holds back its
	// "taking too long" error meanwhile, since the band already says what is happening.
	api.retrying = () => waitingRetries > 0;

	const BAND_STYLE = [
		'position:fixed;left:50%;top:max(10px,env(safe-area-inset-top));transform:translateX(-50%);',
		'z-index:99998;padding:8px 16px;border-radius:999px;font-size:15px;line-height:1.4;',
		'background:var(--bg2,#1b1f2a);color:var(--text,#e8eaf0);border:1px solid var(--yellow,#e0a800);',
		'box-shadow:0 6px 20px rgba(0,0,0,.3);pointer-events:none',
	].join('');

	const buildBand = () => {
		const node = document.createElement('div');
		node.id = 'naotaKetNoiLai';
		node.setAttribute('role', 'status');
		node.style.cssText = BAND_STYLE;
		return node;
	};

	const showBand = (visible) => {
		try {
			if (visible) {
				band = band || buildBand();
				// Before the dictionary arrives (it is being retried too while the server starts), show only an
				// ellipsis, never the raw key.
				const label = window.t ? window.t('net.reconnecting') : '';
				band.textContent = label && label !== 'net.reconnecting' ? label : '…';
				if (document.body && !band.isConnected) document.body.appendChild(band);
			} else if (band && band.isConnected) {
				band.remove();
			}
		} catch (e) {
			/* the band must never break the call */
		}
	};

	const announceSignedOut = (address, response) => {
		if (!response || !sessionLost(response.status, address, here())) return;
		try {
			window.dispatchEvent(new Event('naota:unauthorized'));
		} catch (e) {
			/* never break the call */
		}
	};

	const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
	// Spread each wait by ±30%. Without it every read of every tab retries on exactly the same beat and lands on a
	// server that just slowed down all at once, slowing it further.
	const jitter = (ms) => Math.round(ms * (0.7 + 0.6 * Math.random()));

	// The real fetch, retrying a read while the server cannot be reached.
	const sendToServer = (address, init) => {
		if (!retryable(address, init, here())) {
			return realFetch(address, init).then((response) => {
				if (!waitingRetries && band && response.ok) showBand(false);
				announceSignedOut(address, response);
				return response;
			});
		}
		let tries = 0;
		let counted = false;
		const setWaiting = (waiting) => {
			if (waiting === counted) return;
			counted = waiting;
			waitingRetries += waiting ? 1 : -1;
			if (waiting) showBand(true);
			else if (waitingRetries <= 0) {
				waitingRetries = 0;
				showBand(false);
			}
		};
		const canRetry = () => tries < RETRY_DELAYS_MS.length;
		const retryLater = () => {
			setWaiting(true);
			return pause(jitter(RETRY_DELAYS_MS[tries++])).then(attempt);
		};
		const succeeded = (response) => {
			if (unreachable(response.status) && canRetry()) return retryLater();
			setWaiting(false);
			announceSignedOut(address, response);
			return response;
		};
		const failed = (error) => {
			if (canRetry()) return retryLater();
			setWaiting(false);
			throw error;
		};
		const attempt = () => realFetch(address, init).then(succeeded, failed);
		return attempt();
	};

	// ── Batched reads: answers on their way (see BATCH_RE above) ──
	const REC_MS = 2500; // a moment's reads are those made this long after it began
	const PENDING_MS = 8000; // a batched answer nobody claimed within this time is dropped
	let pending = {}; // path -> { at, p: Promise<{s, t, b} | null>, res }
	let recordings = []; // moments being recorded: { kind, vars, until, paths, timer }

	const manifestKey = (kind) => 'naota.batch.' + kind;
	const loadManifest = (kind) => {
		try {
			const saved = JSON.parse(localStorage.getItem(manifestKey(kind)) || '[]');
			return Array.isArray(saved) ? saved : [];
		} catch (e) {
			return [];
		}
	};
	const saveManifest = (kind, templates) => {
		try {
			localStorage.setItem(manifestKey(kind), JSON.stringify(templates.slice(0, BATCH_LIMIT)));
		} catch (e) {
			/* storage full or blocked: the next moment simply records again */
		}
	};
	const addUnique = (list, item) => list.indexOf(item) < 0 && list.push(item);

	// A recording that ran its full window replaces the manifest; one cut short (the moment came again) only adds.
	const finishRecording = (recording, complete) => {
		try {
			clearTimeout(recording.timer);
		} catch (e) {
			/* no timer was set */
		}
		recordings = recordings.filter((other) => other !== recording);
		const templates = [];
		recording.paths.forEach((path) => addUnique(templates, templateOf(path, recording.vars)));
		if (!templates.length) return;
		if (!complete) loadManifest(recording.kind).forEach((old) => addUnique(templates, old));
		saveManifest(recording.kind, templates);
	};

	const noteRead = (path) => {
		const now = Date.now();
		for (const recording of recordings)
			if (now <= recording.until) addUnique(recording.paths, path);
	};

	// Hand each server-sent event of the decoded text to `each`.
	const splitEvents = (text, each) => {
		for (const block of String(text).split('\n\n')) {
			const data = block
				.split('\n')
				.filter((line) => line.indexOf('data: ') === 0)
				.map((line) => line.slice(6));
			const payload = data.join('\n');
			if (!payload) continue;
			try {
				each(JSON.parse(payload));
			} catch (e) {
				/* a broken event is skipped; its read goes to the server */
			}
		}
	};

	// Read the server-sent events of POST /batch, passing each one to `each` as it arrives.
	const readEvents = (response, each) => {
		const streams = response.body && response.body.getReader && typeof TextDecoder !== 'undefined';
		if (!streams) return response.text().then((text) => splitEvents(text, each));
		const reader = response.body.getReader();
		const decoder = new TextDecoder();
		let carry = '';
		const next = () =>
			reader.read().then((chunk) => {
				if (chunk.done) return void splitEvents(carry + '\n\n', each);
				carry += decoder.decode(chunk.value, { stream: true });
				const end = carry.lastIndexOf('\n\n');
				if (end >= 0) {
					splitEvents(carry.slice(0, end + 2), each);
					carry = carry.slice(end + 2);
				}
				return next();
			});
		return next();
	};

	// After an update the Partners chat box once stayed locked, hard reload or not. The cause is fixed in sendBatch
	// below; this is the safety net under it. A read used to wait for its batched answer without limit, so anything
	// that kept the answer away (a read stuck on the server, a proxy holding the stream, a bug like that one) left the
	// page waiting forever. Now a batched answer still missing ANSWER_WAIT_MS after the page asked is given up: the read
	// goes to the server alone, and this tab stops batching (batchOff) so later moments do not wait again. Batching
	// only ever saves a round trip; it must never cost one.
	const LATE_AFTER_MS = 4000;
	let batchingStopped = false;
	api.ANSWER_WAIT_MS = LATE_AFTER_MS;
	api.batchOff = () => batchingStopped;

	const sendBatch = (paths) => {
		const now = Date.now();
		// The Partners chat box that stayed locked: answers go to THIS batch's own entries (`entries`) and are never
		// looked up in `pending` again. A write in between (POST /seen goes out on every partner click) swaps
		// `pending` for a fresh object, so a lookup there found nothing and a read already waiting on its entry (the
		// chat's messages) waited forever; the chat box unlocks only once those messages are read.
		const entries = {};
		for (const path of paths) {
			const entry = { at: now, res: null };
			entry.p = new Promise((resolve) => (entry.res = resolve));
			pending[path] = entries[path] = entry;
		}
		const settle = (path, answer) => {
			const entry = entries[path];
			if (entry && entry.res) {
				entry.res(answer);
				entry.res = null;
			}
		};
		const request = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ paths: paths }),
		};
		realFetch('/batch', request)
			.then((response) => {
				if (!response.ok) throw new Error('batch ' + response.status);
				return readEvents(response, (event) => event && event.p && settle(event.p, event));
			})
			.catch(() => (batchingStopped = true))
			.then(() => paths.forEach((path) => settle(path, null)));
	};

	// The network for a read: its batched answer when one is on the way (waited for at most ANSWER_WAIT_MS),
	// otherwise the server.
	const viaNetwork = (address, init) => {
		const path = batchable(address, init, here());
		const entry = path && pending[path];
		if (!entry || Date.now() - entry.at > PENDING_MS) return sendToServer(address, init);
		const timeout = new Promise((resolve) => setTimeout(() => resolve('late'), LATE_AFTER_MS));
		return Promise.race([entry.p, timeout]).then((answer) => {
			if (answer === 'late') {
				batchingStopped = true;
				if (pending[path] === entry) delete pending[path];
				return sendToServer(address, init);
			}
			if (!answer || !answer.s || unreachable(answer.s)) return sendToServer(address, init);
			const headers = { 'Content-Type': answer.t || 'application/json' };
			return new Response(answer.b, { status: answer.s, headers: headers });
		});
	};

	// ── Kept copies for the console pages (see COPY_PATHS above) ──
	let copies = {}; // key -> { at, text, status, ct }
	const inflight = {}; // key -> Promise<Response>, at most one request in flight per key
	let page = ''; // console page being drawn (console.js reports it through api.pageStart)
	let readThisVisit = {}; // keys read during this page visit; a changed answer to one of them redraws the page
	let visitAt = 0; // when the current page visit began
	const EARLY_MS = 2500; // reads this soon after the visit began belong to its first drawing and may use a copy

	const youngerThan = (stamp, maxAge, now) => now - stamp <= maxAge;

	// A moment begins: "boot", "page:<id>" or "chat" ({sid}). What it read last time leaves in one batch, and what it
	// reads this time is recorded.
	const beginMoment = (kindGiven, varsGiven) => {
		const kind = String(kindGiven || '');
		const vars = varsGiven || {};
		if (!kind) return;
		recordings
			.filter((recording) => recording.kind === kind)
			.forEach((recording) => finishRecording(recording, false));
		const recording = { kind: kind, vars: vars, until: Date.now() + REC_MS, paths: [] };
		try {
			recording.timer = setTimeout(() => finishRecording(recording, true), REC_MS + 100);
		} catch (e) {
			/* without timers the recording ends with the next visit of the same moment */
		}
		recordings.push(recording);
		const now = Date.now();
		const wanted = [];
		for (const template of loadManifest(kind)) {
			const path = fillTemplate(template, vars);
			if (!path || wanted.indexOf(path) >= 0) continue;
			const entry = pending[path];
			const copy = copies[path];
			const waiting = entry && youngerThan(entry.at, PENDING_MS, now);
			const kept = copy && youngerThan(copy.at, HOLD_MS, now);
			if (!waiting && !kept) wanted.push(path);
		}
		if (wanted.length >= 2 && !batchingStopped) sendBatch(wanted.slice(0, BATCH_LIMIT));
	};
	api.visit = beginMoment;

	const answerFromCopy = (copy) =>
		new Response(copy.text, { status: copy.status, headers: { 'Content-Type': copy.ct } });

	// Tell console.js to redraw when the answer for `key` differs from the copy the page was drawn from.
	const redrawIfChanged = (key, previous, text) => {
		if (!previous || previous.text === text || !page || !readThisVisit[key]) return;
		try {
			const detail = { page: page, key: key };
			window.dispatchEvent(new CustomEvent('naota:page-data', { detail: detail }));
		} catch (e) {
			/* a missed redraw only leaves the older copy on screen */
		}
	};

	// Keep the answer's text as the copy for `key`.
	const keep = (key, response) => {
		if (!response.ok) {
			delete copies[key];
			return Promise.resolve(response);
		}
		const stored = (text) => {
			const previous = copies[key];
			const type = response.headers.get('Content-Type') || 'application/json';
			copies[key] = { at: Date.now(), text: text, status: response.status, ct: type };
			redrawIfChanged(key, previous, text);
			return response;
		};
		return response
			.clone()
			.text()
			.then(stored, () => response);
	};

	// One shared request per key. It never carries a caller's signal: one caller giving up must not cancel it for
	// the others.
	const sharedRefetch = (key, address, init) => {
		if (inflight[key]) return inflight[key];
		const options = {};
		const given = init || {};
		for (const name in given) if (name !== 'signal') options[name] = given[name];
		const request = viaNetwork(address, options).then((response) => keep(key, response));
		inflight[key] = request;
		const release = () => inflight[key] === request && delete inflight[key];
		request.then(release, release);
		return request;
	};

	const cloneOf = (response) => response.clone();

	const copyOrServer = (key, address, init) => {
		const now = Date.now();
		const copy = copies[key];
		const drawing = now - visitAt <= EARLY_MS;
		readThisVisit[key] = true;
		if (copy && youngerThan(copy.at, HOLD_MS, now)) return Promise.resolve(answerFromCopy(copy));
		if (copy && drawing && youngerThan(copy.at, COPY_MAX_AGE_MS, now)) {
			sharedRefetch(key, address, init).catch(() => {});
			return Promise.resolve(answerFromCopy(copy));
		}
		// No usable copy. A caller with its own timeout keeps its own request; everyone else shares one.
		if (!ownTimeout(init)) return sharedRefetch(key, address, init).then(cloneOf);
		return viaNetwork(address, init)
			.then((response) => keep(key, response))
			.then(cloneOf);
	};

	// console.js: a page starts drawing (a visit or a redraw); its first read of each key may use a copy again.
	api.pageStart = (id) => {
		page = String(id || '');
		readThisVisit = {};
		visitAt = Date.now();
		api.visit('page:' + page);
	};

	// Forget every kept copy (a chat turn ended, so Naota may have changed what the pages show).
	api.forget = () => {
		copies = {};
		shared = {};
	};

	const wrappedFetch = (address, init) => {
		const origin = here();
		// A write: whatever was kept may be out of date now.
		if (!leavesCopies(address, init, origin)) {
			shared = {};
			copies = {};
			pending = {};
		}
		const recorded = recordings.length ? batchable(address, init, origin) : '';
		if (recorded) noteRead(recorded);
		const copyKey = copyKeyOf(address, init, origin);
		if (copyKey) return copyOrServer(copyKey, address, init);
		const key = shareKey(address, init, origin);
		if (!key) return viaNetwork(address, init);
		const now = Date.now();
		let slot = shared[key];
		if (!slot || now - slot.since > HOLD_MS) {
			slot = { since: now, answer: viaNetwork(address, init) };
			shared[key] = slot;
			// A failed answer is forgotten at once, so the next call really asks again.
			const drop = () => shared[key] === slot && delete shared[key];
			slot.answer.then((response) => response.ok || drop(), drop);
		}
		return slot.answer.then(cloneOf);
	};
	window.fetch = wrappedFetch;
	window.NaotaFetchGop = api;
	// The app's start is a moment too: from the second start on, its reads leave in one batch.
	api.visit('boot');
})();
