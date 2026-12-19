/* background-strip.js: the header pill that says whether background work is running for this chat.
 *
 * The owner could not tell whether a job handed over in chat ever started, so the pill shows exactly one
 * of three states:
 *   - green dot: work is really running now;
 *   - amber triangle: work was handed over but waits in the queue because self-driving is off
 *     (the case that is easy to mistake for running);
 *   - nothing: no work, or only reminders waiting for their time (they are noise here).
 * One line in the top status line (shared with status-line.js); pressing it drops a list below.
 */
(function () {
	'use strict';

	// Dictionary lookup. In the page this is window.t; under node (the tests) `window` does not exist,
	// so probe it with typeof and fall back to reading vi.json.
	function tw(key, params) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, params);
		try {
			const phrase = require('./i18n/vi.json')[key] || key;
			return String(phrase).replace(/\{(\w+)\}/g, (whole, name) =>
				params && params[name] != null ? String(params[name]) : whole,
			);
		} catch (err) {
			return key;
		}
	}

	// Poll pace: close while the pill is up, sparse when there is nothing to show, very sparse in a
	// hidden tab (coming back to the tab asks at once anyway).
	const PACE_SHOWN_MS = 6000;
	const PACE_EMPTY_MS = 20000;
	const PACE_HIDDEN_TAB_MS = 60000;
	// The pill is a glance; the full list lives on the Tasks page.
	const MAX_CHIP = 4;

	const STATUS_KEYS = {
		running: 'bgs.status.running',
		review: 'bgs.status.review',
		blocked: 'bgs.status.blocked',
		ready: 'bgs.status.ready',
		todo: 'bgs.status.todo',
		triage: 'bgs.status.triage',
		enabled: 'bgs.status.enabled',
		pending: 'bgs.status.pending',
	};
	const KIND_KEYS = {
		task: 'bgs.kind.task',
		loop: 'bgs.kind.loop',
		reminder: 'bgs.kind.reminder',
		job: 'bgs.kind.job',
	};
	const statusLabel = (status) => (STATUS_KEYS[status] ? tw(STATUS_KEYS[status]) : status);
	const kindLabel = (kind) => (KIND_KEYS[kind] ? tw(KIND_KEYS[kind]) : kind);

	/* Every "show or not, and what" rule, as a pure function: no DOM, so node can test it. */
	function quyetDinh(answer) {
		const data = answer || {};
		const items = data.items || [];
		// A server without `level` still sends the counts.
		let level = data.level;
		if (!level) {
			if (data.running_count) level = 'run';
			else if (data.stalled_count) level = 'stall';
			else level = 'idle';
		}
		const visibleLevel = level === 'run' || level === 'stall';
		if (!items.length || !visibleLevel) {
			return { hien: false, muc: 'idle', dau: '', chips: [], them: 0, warn: '' };
		}

		const isRun = level === 'run';
		// Only the jobs that cause this level; an old server marks none as `stalled`, then take all.
		let picked = items.filter((item) => (isRun ? item.status === 'running' : !!item.stalled));
		if (picked.length === 0) picked = items;
		const extra = Math.max(0, picked.length - MAX_CHIP);
		const chips = picked.slice(0, MAX_CHIP);

		const total = (isRun ? data.running_count : data.stalled_count) || chips.length;
		let headline = tw(isRun ? 'bgs.dau_run' : 'bgs.dau_stall', { count: total });
		const mineCount = chips.filter((chip) => chip.mine).length;
		if (mineCount > 0) headline += ' · ' + tw('bgs.cua_hoi_thoai', { count: mineCount });

		const warning = isRun ? '' : tw('bgs.warn_xep_hang', { muc: data.orchestration || 'off' });
		// The job this chat handed over is the one the owner is waiting for, so it leads.
		const lead = chips.find((chip) => chip.mine) || chips[0];
		return {
			hien: true,
			muc: level,
			dau: headline,
			chips: chips,
			them: extra,
			warn: warning,
			chinh: lead,
			con: Math.max(0, total - 1),
		};
	}

	// "How long has it run", from `at` in server seconds and `nowMs` in milliseconds. One body for the
	// long wording (tuoi) and the short one of the status line (shortAge).
	function ageWording(at, nowMs, keys) {
		const nowSec = (nowMs || Date.now()) / 1000;
		const elapsed = Math.max(0, Math.floor(nowSec - (Number(at) || 0)));
		if (!at || elapsed < 60) return tw(keys.now);
		const minutes = Math.floor(elapsed / 60);
		if (minutes < 60) return tw(keys.min, { n: minutes });
		return tw(keys.hour, { h: Math.floor(minutes / 60), m: minutes % 60 });
	}
	const LONG_AGE = { now: 'bgs.age_now', min: 'bgs.age_min', hour: 'bgs.age_hour' };
	const SHORT_AGE = {
		now: 'bgs.age_short_now',
		min: 'bgs.age_short_min',
		hour: 'bgs.age_short_hour',
	};
	const tuoi = (at, nowMs) => ageWording(at, nowMs, LONG_AGE);
	// "12 min", "1 h 7 min", "just started".
	const shortAge = (at, nowMs) => ageWording(at, nowMs, SHORT_AGE);

	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { quyetDinh: quyetDinh, tuoi: tuoi, shortAge: shortAge };
	}
	// Under node only the pure helpers above are wanted.
	if (typeof document === 'undefined') return;

	let pollTimer = null;
	let requestOpen = false;
	let lastKey = '';
	let pillShown = false;
	let polling = false;
	// The drop-down stays open across polls until the owner closes it.
	let popOpen = false;
	// The last answer drawn, drawn again once the dictionary arrives.
	let lastData = null;

	const host = () => document.getElementById('bgStrip');

	function currentSession() {
		try {
			return (window.NaotaSessions && window.NaotaSessions.current()) || '';
		} catch (err) {
			return '';
		}
	}

	function currentBrain() {
		try {
			return (window.NaotaSessions && window.NaotaSessions.brain()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	}

	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"]/g, (ch) => HTML_ESCAPES[ch]);

	function clearStrip() {
		const box = host();
		if (box) {
			box.hidden = true;
			box.innerHTML = '';
		}
		lastKey = '';
		pillShown = false;
		popOpen = false;
	}

	function refreshAges() {
		const box = host();
		if (!box) return;
		for (const node of box.querySelectorAll('.bg-age[data-at]')) {
			node.textContent = shortAge(Number(node.getAttribute('data-at')));
		}
	}

	function setPopOpen(open) {
		const box = host();
		if (!box) return;
		popOpen = !!open;
		const pop = box.querySelector('.bg-pop');
		const pill = box.querySelector('.bg-pill');
		if (pop) pop.hidden = !popOpen;
		if (pill) pill.setAttribute('aria-expanded', popOpen ? 'true' : 'false');
		if (popOpen) refreshAges();
	}

	// A press outside the strip, or Escape, closes the drop-down.
	document.addEventListener('click', (ev) => {
		const box = host();
		if (!popOpen || !box || box.contains(ev.target)) return;
		setPopOpen(false);
	});
	document.addEventListener('keydown', (ev) => {
		if (!popOpen || ev.key !== 'Escape') return;
		setPopOpen(false);
		const box = host();
		const pill = box && box.querySelector('.bg-pill');
		if (pill) pill.focus();
	});

	// A stalled job wears this triangle where a running one has the green dot.
	const WARN_SVG =
		'<svg class="bg-warn-ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5 2.5 20h19L12 3.5Z"/>' +
		'<path d="M12 10v4.5M12 17.2v.3"/></svg>';
	const DOT = '<span class="bg-dot" aria-hidden="true"></span>';

	function openTasksPage() {
		setPopOpen(false);
		try {
			window.Alpine.store('nav').go('kanban');
		} catch (err) {
			location.hash = '#p=kanban';
		}
	}

	// The Tasks page's self-driving switch, one press away in the warning.
	function switchSelfDrivingOn(button) {
		button.disabled = true;
		const form = new FormData();
		form.append('brain', currentBrain());
		form.append('mode', 'auto');
		const release = () => {
			button.disabled = false;
		};
		fetch('/kanban/orchestration', { method: 'POST', body: form, credentials: 'same-origin' })
			.then((res) => res.json())
			.then((reply) => {
				if (!reply || !reply.ok) return release();
				lastKey = '';
				fetchAndDraw();
			})
			.catch(release);
	}

	// Feed the orb its two counters; a broken orb must not stop the strip.
	function tellOrb(answer) {
		const running = (answer && answer.running_count) || 0;
		const voiceJobs = (answer && answer.voice_count) || 0;
		try {
			if (window.NaotaOrb) window.NaotaOrb.setBackground(running);
		} catch (err) {}
		try {
			if (window.NaotaOrb && window.NaotaOrb.setVoiceJobs) window.NaotaOrb.setVoiceJobs(voiceJobs);
		} catch (err) {}
	}

	const ageSpan = (cls, at) =>
		'<span class="' + cls + '" data-at="' + esc(at) + '">' + esc(shortAge(at)) + '</span>';

	function rowHtml(chip, mark) {
		const live = chip.status === 'running';
		const tip = kindLabel(chip.kind) + ' · ' + statusLabel(chip.status) + ': ' + chip.title;
		let cls = 'bg-row';
		if (chip.mine) cls += ' mine';
		if (live) cls += ' on';
		// A loop has no start time (`at` is 0), so it gets its status rather than an age since 1970.
		const tail =
			live && chip.at
				? ageSpan('bg-age', chip.at)
				: '<span class="bg-row-st">' + esc(statusLabel(chip.status)) + '</span>';
		const mineTag = chip.mine
			? '<span class="bg-row-mine">' + esc(tw('bgs.chip_mine_short')) + '</span>'
			: '';
		return [
			'<li class="' + cls + '" title="' + esc(tip) + '">',
			mark,
			'<span class="bg-row-title">' + esc(chip.title) + '</span>',
			mineTag,
			tail,
			'</li>',
		].join('');
	}

	/* The pill: mark, the lead job, its age on the right, "+N", a caret. `.bg-pill-short` is the chip form
	   used when an appointment countdown takes the line (status-line.js). */
	function pillHtml(plan, stalled, mark) {
		const lead = plan.chinh || {};
		const count = stalled ? plan.chips.length + plan.them : plan.con + 1;
		let meta = '';
		if (stalled) meta = '<span class="bg-pill-meta">' + esc(tw('bgs.meta_stall')) + '</span>';
		else if (lead.at) meta = ageSpan('bg-pill-meta bg-age', lead.at);
		const more = !stalled && plan.con ? '<span class="bg-pill-more">+' + plan.con + '</span>' : '';
		const shortForm = tw(stalled ? 'bgs.short_stall' : 'bgs.short_run', { count: count });
		return [
			'<button type="button" class="bg-pill" aria-haspopup="dialog" aria-controls="bgPop"',
			' aria-expanded="false" title="' + esc(plan.dau + ' · ' + tw('bgs.pill_hint')) + '">',
			mark,
			'<span class="bg-pill-txt">' + esc(lead.title || plan.dau) + '</span>',
			'<span class="bg-pill-short">' + esc(shortForm) + '</span>',
			'<span class="bg-pill-n">' + count + '</span>',
			meta,
			more,
			'<span class="bg-caret" aria-hidden="true"></span></button>',
		].join('');
	}

	function popHtml(plan, mark) {
		const rows = plan.chips.map((chip) => rowHtml(chip, mark));
		if (plan.them) {
			rows.push(
				'<li class="bg-row bg-row-more">' + esc(tw('bgs.chip_more', { so: plan.them })) + '</li>',
			);
		}
		const warning = plan.warn
			? '<div class="bg-warn"><span>' +
				esc(tw('bgs.warn_short')) +
				'</span><button type="button" class="bg-warn-btn">' +
				esc(tw('bgs.turn_on')) +
				'</button></div>'
			: '';
		return [
			'<div class="bg-pop" id="bgPop" role="dialog" aria-label="' + esc(plan.dau) + '" hidden>',
			'<div class="bg-pop-head"><b>' + esc(plan.dau) + '</b>',
			'<button type="button" class="bg-link">' + esc(tw('bgs.open_short')) + '</button></div>',
			'<ul class="bg-list">' + rows.join('') + '</ul>',
			warning,
			'</div>',
		].join('');
	}

	function wireButtons(box) {
		const pill = box.querySelector('.bg-pill');
		if (pill) {
			pill.onclick = (ev) => {
				ev.stopPropagation();
				setPopOpen(!popOpen);
			};
		}
		const link = box.querySelector('.bg-link');
		if (link) link.onclick = openTasksPage;
		const switchButton = box.querySelector('.bg-warn-btn');
		if (switchButton) {
			switchButton.onclick = (ev) => {
				ev.stopPropagation();
				switchSelfDrivingOn(switchButton);
			};
		}
	}

	function draw(answer) {
		const box = host();
		if (!box) return;
		lastData = answer;
		tellOrb(answer);
		const plan = quyetDinh(answer);
		if (!plan.hien) return clearStrip();

		pillShown = true;
		// Same state as last time: only the ages move, the DOM stays (no flicker).
		const stateKey = JSON.stringify([
			plan.muc,
			plan.dau,
			plan.them,
			plan.chips.map((chip) => [chip.kind, chip.id, chip.status, chip.mine, chip.title].join('|')),
		]);
		if (stateKey === lastKey) return refreshAges();
		lastKey = stateKey;

		const stalled = plan.muc === 'stall';
		const mark = stalled ? WARN_SVG : DOT;
		box.hidden = false;
		box.className = 'bg-strip bg-' + plan.muc;
		box.innerHTML = pillHtml(plan, stalled, mark) + popHtml(plan, mark);
		wireButtons(box);
		if (popOpen) setPopOpen(true);
	}

	function fetchAndDraw() {
		if (!host() || requestOpen) return null;
		const session = currentSession();
		requestOpen = true;
		const url =
			'/background?brain=' +
			encodeURIComponent(currentBrain()) +
			'&chat_id=' +
			encodeURIComponent(session ? 'web:' + session : '');
		return (
			fetch(url, { credentials: 'same-origin' })
				.then((res) => res.json())
				.then((answer) => {
					if (answer && answer.ok) draw(answer);
				})
				// Offline: keep the strip as it is rather than blink it away.
				.catch(() => {})
				.then(() => {
					requestOpen = false;
				})
		);
	}

	// The next poll is planned only after the answer, since its pace depends on whether the pill is up.
	function pollRound() {
		if (pollTimer) {
			clearTimeout(pollTimer);
			pollTimer = null;
		}
		const planNext = () => {
			if (!polling) return;
			let wait = pillShown ? PACE_SHOWN_MS : PACE_EMPTY_MS;
			if (document.hidden) wait = PACE_HIDDEN_TAB_MS;
			pollTimer = setTimeout(pollRound, wait);
		};
		const pending = fetchAndDraw();
		if (pending && pending.then) pending.then(planNext, planNext);
		else planNext();
	}

	function startPolling() {
		if (polling) return;
		polling = true;
		pollRound();
	}

	function stopPolling() {
		polling = false;
		if (pollTimer) {
			clearTimeout(pollTimer);
			pollTimer = null;
		}
	}

	// Back on the tab: ask now, an old count would read as "it stopped".
	document.addEventListener('visibilitychange', () => {
		if (!document.hidden) pollRound();
	});

	if (document.readyState === 'loading')
		document.addEventListener('DOMContentLoaded', startPolling);
	else startPolling();

	// The first answer can beat the dictionary (slow phone, freshly restarted server) and would show bare
	// keys such as `bgs.dau_stall` until the next poll; redraw it when the words land or the language changes.
	window.addEventListener('naota:i18n', () => {
		if (lastData) draw(lastData);
	});

	// Switching chats clears the strip at once, so the previous chat's jobs never linger.
	window.NaotaBackground = {
		refresh: fetchAndDraw,
		reset: () => {
			clearStrip();
			fetchAndDraw();
		},
		start: startPolling,
		stop: stopPolling,
	};
})();
