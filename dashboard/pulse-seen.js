/* "Seen" events for assistant messages.

   An assistant message that stays in view for at least 1.5 seconds while the tab is visible is
   reported once, in batches, with POST /seen {context_ref, message_ids, session_id?}. Exactly two
   kinds of element are watched, nothing else:
   - team chat: `.tm-msg-agent[data-mid]` inside a `[data-seen-team]` frame (teams.js), context
     `team:<id>`;
   - private chat: the reply bubble `.msg-naota[data-mid][data-sid]` (chat-reactions.js), context
     `session:<session id>`. The server only records assistant messages of `agent:<slug>`
     sessions; any other session (the main Chat page) answers `agent: false` and the page stops
     reporting it.

   `createTracker` is pure (clock, timers and sender are injected) so node can test it with a fake
   clock; `start` wires it to IntersectionObserver, visibilitychange and MutationObserver. */
(function () {
	'use strict';

	const DWELL_MS = 1500;
	const FLUSH_MS = 2000;
	const MAX_BATCH = 50;
	const SELECTOR = '.tm-msg-agent[data-mid], .msg-naota[data-mid][data-sid]';

	const keyFor = (ctx, mid) => ctx + '#' + mid;

	/** Split one context's ids into POST-sized jobs. */
	const jobsFor = (ctx, batch) =>
		Array.from({ length: Math.ceil(batch.ids.length / MAX_BATCH) }, (_, n) => ({
			ctx: ctx,
			sid: batch.sid,
			ids: batch.ids.slice(n * MAX_BATCH, (n + 1) * MAX_BATCH),
		}));

	function createTracker(options) {
		const opts = options || {};
		const schedule = opts.setTimeout || setTimeout;
		const cancel = opts.clearTimeout || clearTimeout;
		const send = opts.post; // (ctx, ids, sessionId) -> Promise<{agent}>
		let tabVisible = opts.visible !== false;
		const watching = new Map(); // key -> {ctx, mid, sid, timer}
		const reported = new Set(); // keys already reported, never sent again
		const silenced = new Set(); // contexts the server said are not an assistant's
		const pending = new Map(); // ctx -> {sid, ids}
		let flushTimer = null;

		const queueFor = (entry) =>
			pending.get(entry.ctx) ||
			pending.set(entry.ctx, { sid: entry.sid || '', ids: [] }).get(entry.ctx);

		/** The dwell time has passed: report the message if it is still in view on a shown tab. */
		const dwelled = (key, entry) => {
			entry.timer = null;
			if (!tabVisible || !watching.has(key) || reported.has(key)) return;
			reported.add(key);
			queueFor(entry).ids.push(entry.mid);
			flushTimer = flushTimer || schedule(flush, FLUSH_MS);
		};

		const startDwell = (key) => {
			const entry = watching.get(key);
			const blocked =
				!entry || entry.timer || !tabVisible || reported.has(key) || silenced.has(entry.ctx);
			if (!blocked) entry.timer = schedule(() => dwelled(key, entry), DWELL_MS);
		};

		const stopDwell = (key) => {
			const entry = watching.get(key);
			if (!entry || !entry.timer) return;
			cancel(entry.timer);
			entry.timer = null;
		};

		const enter = (ctx, mid, sid) => {
			if (!ctx || mid == null || silenced.has(ctx)) return;
			const id = Number(mid);
			const key = keyFor(ctx, id);
			if (reported.has(key)) return;
			if (!watching.has(key)) watching.set(key, { ctx: ctx, mid: id, sid: sid || '', timer: null });
			startDwell(key);
		};

		const leave = (ctx, mid) => {
			const key = keyFor(ctx, Number(mid));
			stopDwell(key);
			watching.delete(key);
		};

		const setVisible = (value) => {
			tabVisible = Boolean(value);
			const toggle = tabVisible ? startDwell : stopDwell;
			Array.from(watching.keys()).forEach(toggle);
		};

		// A network error lets the next sighting report again: nothing lost, nothing piled up.
		const forgetJob = (job) => job.ids.forEach((mid) => reported.delete(keyFor(job.ctx, mid)));
		const noteReply = (job, reply) => {
			if (reply && reply.agent === false) silenced.add(job.ctx);
		};
		const deliver = (job) =>
			send
				? Promise.resolve(send(job.ctx, job.ids, job.sid)).then(
						(reply) => noteReply(job, reply),
						() => forgetJob(job),
					)
				: null;

		const flush = () => {
			flushTimer = null;
			const jobs = Array.from(pending, ([ctx, batch]) => jobsFor(ctx, batch)).flat();
			pending.clear();
			return Promise.all(jobs.map(deliver));
		};

		const state = () => ({
			inView: Array.from(watching.keys()),
			sent: Array.from(reported),
			muted: Array.from(silenced),
			queued: JSON.parse(JSON.stringify(Object.fromEntries(pending))),
		});

		return { enter, leave, setVisible, flush, state };
	}

	/* The tracking context of one element, or null when it is not watched. */
	const contextOf = (el) => {
		const raw = el && el.getAttribute ? el.getAttribute('data-mid') : null;
		const has = (name) => Boolean(raw && el.classList && el.classList.contains(name));
		const mid = Number(raw);
		const frame = has('tm-msg-agent') && el.closest ? el.closest('[data-seen-team]') : null;
		const team = frame && frame.getAttribute('data-seen-team');
		if (has('tm-msg-agent')) return team ? { ctx: 'team:' + team, mid: mid, sid: '' } : null;
		const sid = has('msg-naota') ? el.getAttribute('data-sid') : null;
		return sid ? { ctx: 'session:' + sid, mid: mid, sid: sid } : null;
	};

	const postSeen = (ctx, ids, sid) => {
		const payload = { context_ref: ctx, message_ids: ids };
		if (sid) payload.session_id = sid;
		const request = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		};
		const read = (res) => (res.ok ? res.json() : Promise.reject(new Error(String(res.status))));
		return fetch('/seen', request).then(read);
	};

	const start = () => {
		const unsupported =
			typeof window === 'undefined' || typeof IntersectionObserver === 'undefined';
		if (unsupported || window.__naotaSeen) return null;
		const tracker = createTracker({
			visible: document.visibilityState === 'visible',
			post: postSeen,
		});
		const observed = typeof WeakSet !== 'undefined' ? new WeakSet() : null;

		const onIntersect = (entries) =>
			entries.forEach((entry) => {
				const where = contextOf(entry.target);
				const shown = entry.isIntersecting && entry.intersectionRatio >= 0.5;
				if (where && shown) tracker.enter(where.ctx, where.mid, where.sid);
				else if (where) tracker.leave(where.ctx, where.mid);
			});
		const viewport = new IntersectionObserver(onIntersect, { threshold: [0, 0.5, 1] });

		const observe = (el) => {
			if (observed && observed.has(el)) return;
			if (observed) observed.add(el);
			viewport.observe(el);
		};

		const watchTree = (root) =>
			root && root.querySelectorAll && root.querySelectorAll(SELECTOR).forEach(observe);

		const onAdded = (node) => {
			if (node.nodeType !== 1) return;
			if (node.matches && node.matches(SELECTOR)) observe(node);
			watchTree(node);
		};
		const onMutations = (records) =>
			records.forEach((change) =>
				change.type === 'attributes'
					? watchTree(change.target.parentNode || change.target)
					: Array.from(change.addedNodes || []).forEach(onAdded),
			);

		const syncVisibility = () => tracker.setVisible(document.visibilityState === 'visible');
		document.addEventListener('visibilitychange', syncVisibility);
		new MutationObserver(onMutations).observe(document.body, {
			childList: true,
			subtree: true,
			attributes: true,
			attributeFilter: ['data-mid'],
		});
		watchTree(document.body);
		window.__naotaSeen = tracker;
		return tracker;
	};

	const exported = { createTracker, contextOf, start, DWELL_MS, FLUSH_MS, SELECTOR };
	if (typeof window !== 'undefined') {
		window.NaotaSeen = exported;
		if (document.readyState !== 'loading') start();
		else document.addEventListener('DOMContentLoaded', start);
	}
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
