// status-line.js: the status line in the middle of the header.
//
// The header's empty middle works like a phone's status bar. Three layers take turns on it:
//   - background work (#bgStrip, drawn by background-strip.js) fills the line while a job runs;
//   - a fresh notice (#statusNotice) slides across the whole line. It is text only (no tag and
//     no Open button, so as much text as possible fits), stays 8 seconds (6 on a phone, where it
//     also covers the menu and the bell), holds still while the pointer rests on it, then slides
//     off and the bell's count gives a nod;
//   - an appointment about to begin (#statusAppt): from its reminder until it starts, the line
//     counts it down ("K9 team call · 19:30 · in 12 min") and the work pill shrinks to a chip on
//     the right.
//
// Which notices slide down (rules the owner approved on the design page):
//   1. only those that light the bell's "Mine" tab: unread, not filtered by Naota Core or by
//      "Not needed". News about releases lives in /notifications, not in the inbox, so it never
//      slides;
//   2. never a result of the chat the owner is looking at, since it already landed there;
//   3. three or more at once become a single line, "5 new: a · b · c", which opens the bell.
// Pressing a notice opens it as the bell would (its chat, or the task on the Tasks page for a
// reminder from "Mine"); the X hides it early and leaves it unread in the bell.
(() => {
	'use strict';

	const HOLD_MS = 8000;
	const HOLD_PHONE_MS = 6000;
	// Notices arriving close together are collected first, then shown as one or as a group.
	const COLLECT_MS = 600;
	const GROUP_AT = 3;
	const PAUSE_BETWEEN_MS = 550;
	const APPT_POLL_MS = 60000;
	const APPT_REDRAW_MS = 15000;
	const SLIDE_OUT_MS = 420;
	const MIN_HOLD_LEFT_MS = 500;

	// Pure helpers, covered under node by tests/js/test_status_line.js.

	const sameChat = (item, sid) =>
		!!(sid && item.session_id && String(item.session_id) === String(sid));

	// Records an id in `known`; true only the first time it is met, so an item is judged once.
	const firstSight = (known, item) =>
		!!item && item.id != null && !known.has(String(item.id)) && !!known.add(String(item.id));

	// New notices among inbox items: rule 1 drops read, filtered and hidden ones, rule 2 drops
	// the results of the chat on screen.
	const pickNew = (list, known, openSid) =>
		(list || []).filter(
			(item) =>
				firstSight(known, item) &&
				!(item.read || item.filtered || item.hidden) &&
				!sameChat(item, openSid),
		);

	// The next thing to show, taken out of the waiting queue. Rule 3: three or more become one.
	const plan = (waiting) => {
		const size = waiting ? waiting.length : 0;
		if (size === 0) return null;
		return size < GROUP_AT
			? { kind: 'one', items: [waiting.shift()] }
			: { kind: 'group', items: waiting.splice(0, size) };
	};

	// Whole minutes until an appointment begins, rounded up, so it reads "in 1 min" until the start.
	const minutesLeft = (start, now) => Math.max(0, Math.ceil((Number(start) * 1000 - now) / 60000));

	// The appointment to count down: the earliest one still in the future.
	const nextAppt = (list, now) =>
		(list || []).reduce(
			(soonest, item) =>
				item &&
				Number(item.start_ts) * 1000 > now &&
				(soonest === null || item.start_ts - soonest.start_ts < 0)
					? item
					: soonest,
			null,
		);

	if (typeof module === 'object' && module.exports) {
		module.exports = { pickNew, plan, minutesLeft, nextAppt, GROUP_AT };
	}
	if (typeof document !== 'object') return;

	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	const esc = (value) =>
		(value == null ? '' : String(value)).replace(/[&<>"]/g, (ch) => ESCAPES[ch]);
	const tr = (key, vars) => (window.t ? window.t(key, vars) : key);
	const el = (id) => document.getElementById(id);
	const onPhone = () => !!window.matchMedia && window.matchMedia('(max-width: 860px)').matches;
	const inboxApi = () => window.NaotaInbox || null;

	// What `read` returns, or '' when it throws or finds nothing.
	const attempt = (read) => {
		let found = '';
		try {
			found = read() || '';
		} catch (ignored) {}
		return found;
	};

	// The chat on screen right now: the open session, and only while the chat page is visible.
	const openChatSid = () => {
		const page = attempt(() => window.Alpine && (window.Alpine.store('nav') || {}).active);
		const chatShown = !document.hidden && (!page || page === 'home' || page === 'chat');
		return chatShown ? attempt(() => window.NaotaSessions && window.NaotaSessions.current()) : '';
	};

	const known = new Set();
	let primed = false;
	let queue = [];
	let collectTimer = null;
	let current = null; // the plan on screen
	let holdTimer = null;
	let holdLeft = 0;
	let holdFrom = 0;
	let clearTimer = null;
	let upcoming = [];

	const collectSoon = () => {
		clearTimeout(collectTimer);
		collectTimer = setTimeout(showNext, COLLECT_MS);
	};

	// With the bell open a notice is already in plain view.
	const bellOpen = () => {
		const api = inboxApi();
		return !!(api && api.isOpen && api.isOpen());
	};

	const byArrival = (a, b) => (a.ts || 0) - (b.ts || 0);

	function handleInbox(event) {
		const list = (event && event.detail && event.detail.items) || [];
		// The first load only records what is there: an old unread notice belongs in the bell.
		const fresh = pickNew(list, known, primed ? openChatSid() : '');
		if (!primed) {
			primed = true;
			return;
		}
		if (fresh.some((item) => item.source === 'mytask')) loadAppts();
		if (fresh.length === 0 || bellOpen()) return;
		// Oldest first, so they appear in the order they arrived.
		queue.push(...fresh.sort(byArrival));
		collectSoon();
	}

	// The inbox's current copy of a queued item says it has been read since it arrived.
	const readSince = (item, latest) => {
		const copy = latest.find((other) => String(other.id) === String(item.id));
		return !!(copy && copy.read);
	};

	function showNext() {
		if (current || document.hidden) return;
		// Judge again now: the tab may have been hidden when they arrived (so rule 2 could not
		// apply), or the owner may have read them meanwhile.
		const sid = openChatSid();
		const api = inboxApi();
		const latest = (api && api.items && api.items()) || [];
		queue = queue.filter((item) => !readSince(item, latest) && !sameChat(item, sid));
		const next = plan(queue);
		if (next) show(next);
	}

	const textOf = (item) => {
		const api = inboxApi();
		const raw = item || {};
		return api && api.lines
			? api.lines(item)
			: { title: String(raw.title || ''), sub: String(raw.summary || '') };
	};

	const closeButton = () => {
		const label = esc(tr('sl.hide'));
		return (
			`<button type="button" class="stl-x" data-stl-x aria-label="${label}" title="${label}">` +
			'&times;</button><span class="stl-bar" aria-hidden="true"></span>'
		);
	};

	const textSpan = (hint, inner) => `<span class="stl-txt" title="${esc(hint)}">${inner}</span>`;

	const groupHtml = (items) => {
		const joined = items.map((item) => textOf(item).title).join(' · ');
		const count = esc(tr('sl.more', { count: items.length }));
		return `<span class="stl-count">${count}</span>` + textSpan(joined, esc(joined));
	};

	const singleHtml = (item) => {
		const { title, sub } = textOf(item);
		const extra = sub ? '&nbsp;&nbsp;' + esc(sub) : '';
		return textSpan(sub ? `${title}. ${sub}` : title, `<b>${esc(title)}</b>${extra}`);
	};

	const noticeHtml = (shown) =>
		(shown.kind === 'group' ? groupHtml(shown.items) : singleHtml(shown.items[0])) + closeButton();

	function show(next) {
		const box = el('statusNotice');
		if (!box) return;
		clearTimeout(clearTimer);
		current = next;
		holdLeft = onPhone() ? HOLD_PHONE_MS : HOLD_MS;
		box.innerHTML = noticeHtml(next);
		box.hidden = false;
		box.tabIndex = 0;
		box.classList.remove('show', 'paused');
		box.style.setProperty('--stl-hold', holdLeft + 'ms');
		// Reading the width makes the browser paint the closed state, so the slide animates.
		void box.offsetWidth;
		box.classList.add('show');
		startHold();
	}

	const stopHold = () => clearTimeout(holdTimer);

	function startHold() {
		stopHold();
		holdFrom = Date.now();
		holdTimer = setTimeout(hide, holdLeft);
	}

	const setPaused = (on) => el('statusNotice')?.classList.toggle('paused', on);

	function pause() {
		if (current === null) return;
		stopHold();
		holdLeft = Math.max(MIN_HOLD_LEFT_MS, holdLeft - (Date.now() - holdFrom));
		setPaused(true);
	}

	function resume() {
		if (current === null) return;
		setPaused(false);
		startHold();
	}

	// Once the slide out is over, empty the box unless another notice took it meanwhile.
	const emptyLater = (box) =>
		setTimeout(() => current || Object.assign(box, { hidden: true, innerHTML: '' }), SLIDE_OUT_MS);

	function hide() {
		stopHold();
		if (current === null) return;
		current = null;
		const box = el('statusNotice');
		box?.classList.remove('show', 'paused');
		if (box) clearTimer = emptyLater(box);
		bumpBell();
		setTimeout(showNext, PAUSE_BETWEEN_MS);
	}

	function bumpBell() {
		const badge = el('notificationBadge');
		if (!badge || badge.hidden) return;
		badge.classList.remove('bump');
		// Restart the animation from its first frame.
		void badge.offsetWidth;
		badge.classList.add('bump');
	}

	function openCurrent() {
		const shown = current;
		const inbox = inboxApi();
		if (shown === null) return;
		hide();
		if (inbox && shown.kind === 'group') inbox.open?.();
		else inbox?.openItem?.(shown.items[0].id);
	}

	// The countdown to the next appointment.

	const CLOCK_SVG =
		'<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/>' +
		'<path d="M12 7v5l3 2"/></svg>';
	const ignore = () => {};

	const takeAppts = (data) => {
		upcoming = data && data.ok && Array.isArray(data.items) ? data.items : [];
		renderAppt();
	};

	const loadAppts = () =>
		fetch('/my-tasks/next', { cache: 'no-store', credentials: 'same-origin' })
			.then((res) => res.json())
			.then(takeAppts)
			.catch(ignore);

	const apptHtml = (appt, minutes) =>
		[
			CLOCK_SVG,
			`<span class="sa-title">${esc(appt.title)}</span>`,
			`<span class="sa-at">${esc(appt.time)}</span>`,
			`<span class="sa-left">${esc(minutes > 0 ? tr('sl.left_min', { n: minutes }) : tr('sl.left_now'))}</span>`,
		].join('');

	function fillAppt(box, appt, now) {
		box.hidden = false;
		box.title = tr('sl.appt_hint');
		box.dataset.id = appt.id || '';
		box.dataset.brain = appt.brain_ui || '';
		box.innerHTML = apptHtml(appt, minutesLeft(appt.start_ts, now));
	}

	function renderAppt() {
		const box = el('statusAppt');
		const line = el('statusLine');
		if (!box || !line) return;
		const now = Date.now();
		const appt = nextAppt(upcoming, now);
		line.classList.toggle('has-appt', !!appt);
		if (appt) fillAppt(box, appt, now);
		else if (!box.hidden) Object.assign(box, { hidden: true, innerHTML: '' });
	}

	function onNoticeClick(event) {
		const target = event.target;
		const onClose = !!(target && target.closest && target.closest('[data-stl-x]'));
		event.stopPropagation();
		(onClose ? hide : openCurrent)();
	}

	function onNoticeKey(box, event) {
		if (event.target !== box) return;
		if (event.key === 'Escape') return hide();
		if (event.key !== 'Enter' && event.key !== ' ') return;
		event.preventDefault();
		openCurrent();
	}

	const NOTICE_EVENTS = [
		['mouseenter', pause],
		['mouseleave', resume],
		['focusin', pause],
		['focusout', resume],
	];

	function wireNotice(box) {
		box.addEventListener('click', onNoticeClick);
		box.addEventListener('keydown', (event) => onNoticeKey(box, event));
		NOTICE_EVENTS.forEach(([name, handler]) => box.addEventListener(name, handler));
	}

	const openApptTask = (apptBox) =>
		inboxApi()?.openTask?.(apptBox.dataset.id, apptBox.dataset.brain);

	function start() {
		const box = el('statusNotice');
		const apptBox = el('statusAppt');
		if (!box) return;
		// nap-cham.js loads this file late, usually after the inbox's first load: catch up on it.
		const loaded = window.NaotaInbox && window.NaotaInbox.items && window.NaotaInbox.items();
		if (loaded) handleInbox({ detail: { items: loaded } });
		window.addEventListener('naota:inbox', handleInbox);
		wireNotice(box);
		apptBox?.addEventListener('click', () => openApptTask(apptBox));
		document.addEventListener(
			'visibilitychange',
			() => document.hidden || (loadAppts(), collectSoon()),
		);
		window.addEventListener('naota:i18n', renderAppt);
		loadAppts();
		setInterval(() => document.hidden || loadAppts(), APPT_POLL_MS);
		setInterval(renderAppt, APPT_REDRAW_MS);
	}

	window.NaotaStatusLine = { hide, refreshAppt: loadAppts };
	if (document.readyState !== 'loading') start();
	else document.addEventListener('DOMContentLoaded', start);
})();
