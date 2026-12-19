/* loi-may-khach.js: the black box for interface errors (window.NaotaLoiMayKhach).

   A JS error only lives in the browser of whoever hits it, and without catching it there is no way to
   know, say, that a page got an HTML error page back instead of JSON. This file catches errors
   (`error`) and promises that fail with nobody listening (`unhandledrejection`) and sends them to the
   server (POST /client-errors, server/loi_may_khach.py), where the Health page lists them by group.

   It is careful not to become noise itself: each error is sent once per page (same message, file and
   line), at most 20 errors per page load, batched every 2 seconds. Errors that are not Naota's are
   skipped (browser extensions, scripts from elsewhere, a bare "Script error." with no detail). No chat
   content is sent, only technical details.

   Reported line numbers match the source even in the compacted file (server/tinh_gon.py keeps every
   line count). nenGui is a pure function for the tests. */
(() => {
	'use strict';

	const TOI_DA = 20;
	const BATCH_MS = 2000;
	const MAX_MESSAGE = 500;
	const MAX_STACK = 2000;
	// Familiar noise that is not a Naota bug.
	const NOISE_RE = /^(Script error\.?|ResizeObserver loop|.*AbortError|The operation was aborted)/i;
	const EXTENSION_RE = /^(chrome|moz|safari|webkit)-extension:/;
	const BUNDLE_RE = /\/static\/_bundle\/([\w]+)\.js/;
	// The first /static/ frame of a stack: Chrome "at f (http://h/static/x.js?v=1:12:5)",
	// Safari "f@http://h/static/x.js?v=1:12:5".
	const FRAME_RE = /(https?:\/\/[^\s)]+\/static\/[^\s):]+):(\d+):(\d+)/;

	// Is this error worth sending? `goc` is location.origin.
	function nenGui(msg, src, goc) {
		const message = String(msg || '');
		if (message === '' || NOISE_RE.test(message)) return false;
		const file = String(src || '');
		if (file === '') return true;
		if (EXTENSION_RE.test(file)) return false;
		return file.startsWith(goc + '/') || file.startsWith('/');
	}

	// The startup scripts reach the browser as a single bundle (/static/_bundle/<id>.js,
	// server/static_bundle.py). Its first line carries a table of where each file starts
	// ([[first line, file], ...]) and the minifier keeps every file's line count, so bundle line L maps
	// back to the original file and line. Returns [src, line], or null.
	function mapBundle(src, line, maps) {
		const match = BUNDLE_RE.exec(String(src || ''));
		const starts = match && maps && maps[match[1]];
		if (!starts || !line) return null;
		const owner = Array.from(starts)
			.reverse()
			.find(([firstLine]) => line >= firstLine);
		return owner ? ['/static/' + owner[1], line - owner[0] + 1] : null;
	}

	const api = { nenGui, mapBundle, TOI_DA };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined') return;

	let pending = [];
	const alreadySent = new Set();
	let sentCount = 0;
	let flushTimer = 0;

	// The value `read` returns, or '' when it throws.
	const quietly = (read) => {
		let value = '';
		guarded(() => {
			value = read();
		});
		return value;
	};
	const appVersion = () =>
		quietly(() => JSON.parse(document.getElementById('naota-fresh').textContent).version || '');
	const currentPage = () =>
		quietly(() => (window.Alpine && Alpine.store('nav') && Alpine.store('nav').active) || '');

	function flush() {
		flushTimer = 0;
		if (pending.length === 0) return;
		const batch = pending;
		pending = [];
		guarded(() => {
			const request = {
				method: 'POST',
				credentials: 'same-origin',
				keepalive: true,
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ version: appVersion(), errors: batch }),
			};
			fetch('/client-errors', request).catch(() => {});
		});
	}

	function record(kind, msg, src, line, column, stack) {
		const wanted = nenGui(msg, src, location.origin);
		if (!wanted) return;
		const original = mapBundle(src, line, window.__naotaBundleMap);
		if (original) [src, line] = original;
		const file = String(src || '')
			.replace(location.origin, '')
			.replace(/\?v=[\w.]+/, '');
		const key = msg + '|' + file + '|' + line;
		if (alreadySent.has(key) || sentCount >= TOI_DA) return;
		alreadySent.add(key);
		sentCount += 1;
		pending.push({
			loai: kind,
			msg: String(msg).slice(0, MAX_MESSAGE),
			src: file,
			dong: line || 0,
			cot: column || 0,
			stack: String(stack || '').slice(0, MAX_STACK),
			trang: currentPage(),
		});
		if (!flushTimer) flushTimer = setTimeout(flush, BATCH_MS);
	}

	// Run `work`, swallowing anything it throws: the black box must never raise an error itself.
	function guarded(work) {
		try {
			work();
		} catch (err) {
			// Dropping one report is better than breaking the page that hit it.
		}
	}
	const safeRecord = (...args) => guarded(() => record(...args));

	// Report through the first /static/ frame of a stack, when there is one.
	function recordWithStack(kind, msg, stack) {
		const frame = FRAME_RE.exec(stack);
		const file = frame ? frame[1] : '';
		safeRecord(kind, msg, file, frame ? Number(frame[2]) : 0, frame ? Number(frame[3]) : 0, stack);
	}

	const stackOf = (value) => (value && value.stack ? String(value.stack) : '');

	window.addEventListener(
		'error',
		(event) => {
			// A broken image or script also fires "error", on the element rather than on window:
			// that is not a code error.
			if (!event || (event.target && event.target !== window)) return;
			const stack = event.error && event.error.stack;
			safeRecord('error', event.message, event.filename, event.lineno, event.colno, stack);
		},
		true,
	);
	window.addEventListener('unhandledrejection', (event) => {
		const reason = event && event.reason;
		const msg = reason && reason.message ? reason.message : String(reason);
		recordWithStack('promise', msg, stackOf(reason));
	});
	window.addEventListener('pagehide', flush);

	// An error the app caught on purpose (so one bad message does not blank a chat) still reaches the
	// Health page. Customer report 2026-11-20: chats showed a stale last message for a week and nothing
	// was logged, because the chat drawing swallowed its errors. `where` names the step, e.g.
	// "chat.message".
	api.report = (where, err) =>
		guarded(() => {
			const label = where ? '[' + where + '] ' : '';
			const msg = label + (err && err.message ? err.message : String(err));
			recordWithStack('caught', msg, stackOf(err));
		});
	window.NaotaLoiMayKhach = api;
})();
