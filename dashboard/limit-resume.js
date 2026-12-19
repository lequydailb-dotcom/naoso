/* limit-resume.js: the "plan limit reached, it runs again at HH:MM" card in the chat.

   When Claude Code, Codex, Grok Build or Antigravity reports a used-up limit, the server
   (limit_resume.py) records a waiting entry and re-runs that same question once the limit opens
   again. This file only DRAWS that entry's state under the error bubble and sends two actions:
     - the "Continue on its own when the limit resets" box -> {action:"resume_auto", session_id, enabled}
     - the "Run again now" button                         -> {action:"resume_now",  session_id}

   The server keeps the clock. This page never re-sends the message by itself: the schedule keeps
   running with the tab closed or the phone screen off, and when the tab opens again the `hello`
   frame brings the waiting entries back so the card can be redrawn.

   The pure parts (describe, fmtWhen, fmtLeft) need no DOM, so node tests call them directly.
   No long dashes anywhere in this file. */
(function () {
	'use strict';

	var TICK_MS = 20000; // how often the "X minutes left" part is refreshed
	var ENGINE_NAMES = {
		'claude-code': 'Claude Code',
		'codex': 'ChatGPT (Codex)',
		'grok-cli': 'Grok Build',
		'antigravity-cli': 'Antigravity CLI',
	};

	/* Text comes from the dictionary. In the browser that is window.t (i18n/index.js loads before this
	   module). Under node, where tests require() this file, `window` is not declared at all, so reading
	   window.t would throw a ReferenceError; hence the typeof check. There vi.json is read directly so
	   the functions still return real text rather than keys. */
	function fillVars(text, vars) {
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			vars && vars[name] != null ? String(vars[name]) : whole,
		);
	}
	function translate(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			return fillVars(require('./i18n/vi.json')[key] || key, vars);
		} catch (err) {
			return key;
		}
	}

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	var escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	var twoDigits = (number) => String(number).padStart(2, '0');
	var nowSeconds = () => Date.now() / 1000;

	function sameDay(a, b) {
		return (
			a.getFullYear() === b.getFullYear() &&
			a.getMonth() === b.getMonth() &&
			a.getDate() === b.getDate()
		);
	}

	// "13:01" on the same day, "13:01 ngay 06/09" on another day, in the viewer's own time zone.
	function fmtWhen(epochSeconds, now) {
		if (!epochSeconds) return '';
		var target = new Date(epochSeconds * 1000);
		var today = new Date((now == null ? nowSeconds() : now) * 1000);
		var clock = twoDigits(target.getHours()) + ':' + twoDigits(target.getMinutes());
		if (sameDay(target, today)) return clock;
		var day = twoDigits(target.getDate()) + '/' + twoDigits(target.getMonth() + 1);
		return translate('lres.when_other_day', { gio: clock, ngay: day });
	}

	// "1 hour 5 minutes left" / "3 minutes left" / "under a minute left"; zero or negative gives "".
	function fmtLeft(secondsLeft) {
		var total = Math.floor(Number(secondsLeft) || 0);
		if (total <= 0) return '';
		if (total < 60) return translate('lres.left_under_min');
		var hours = Math.floor(total / 3600);
		var minutes = Math.floor((total % 3600) / 60);
		if (hours <= 0) return translate('cs.si_left_min', { so: minutes });
		if (!minutes) return translate('lres.left_hour', { gio: hours });
		return translate('cs.si_left_hm', { gio: hours, phut: minutes });
	}

	// Finished or dropped states: one line of text, no buttons. `reason` only matters for "cancelled",
	// where "stopped" means the owner pressed Stop in this chat (server _stop_web_chat), not a new message.
	var CLOSED_STATES = {
		running: (info, now, view) => {
			view.busy = true;
			return translate('lres.running');
		},
		done: (info, now) => translate('lres.done', { gio: fmtWhen(info.done_at || now, now) }),
		cancelled: (info) =>
			translate(info.reason === 'stopped' ? 'lres.cancelled_stop' : 'lres.cancelled'),
		gone: () => translate('lres.gone'),
		// The error frame just arrived and the server has not said yet whether it scheduled anything:
		// only mention when the limit opens again.
		pending: (info, now, view, when) => (when ? translate('lres.reset_at', { gio: when }) : ''),
	};

	// Why an entry will not run on its own, and the line that explains it.
	function offText(info, when, view) {
		switch (info.reason || 'off') {
			case 'partial':
				// The limit hit in the middle of an answer. Never re-run by itself (a tool may already
				// have run); only the run-again button is offered.
				return translate('lres.partial');
			case 'no_reset':
				return translate('lres.no_reset');
			case 'too_far':
				return translate('lres.too_far', { gio: when });
			case 'max_attempts':
				return translate('lres.max_attempts', { count: info.max_attempts || 3 });
			case 'off':
				view.showAuto = true;
				return when ? translate('lres.off_at', { gio: when }) : translate('lres.off');
			default:
				return when ? translate('lres.reset_at', { gio: when }) : '';
		}
	}

	/* What to draw for one waiting entry (the server's payload):
	     an object with text, left, auto, showAuto, showNow and busy.
	   text is the main line and left the "(X minutes left)" part refreshed on each tick; showAuto says
	   whether the box is drawn and auto whether it is ticked; showNow says whether "Run again now" is
	   drawn, and busy means a run is going (every control locked). */
	function describe(raw, now) {
		var entry = raw || {};
		var current = now == null ? nowSeconds() : now;
		var state = entry.state || 'pending';
		var resumeAt = Number(entry.resume_at) || 0;
		var when = fmtWhen(resumeAt, current);
		var view = {
			text: '',
			left: '',
			auto: !!entry.auto,
			showAuto: false,
			showNow: true,
			busy: false,
		};
		var closed = CLOSED_STATES[state];
		if (closed) {
			view.text = closed(entry, current, view, when);
			view.showNow = false;
			return view;
		}
		// What is left is "scheduled" or "off".
		if (state === 'scheduled' && entry.auto) {
			view.showAuto = true;
			var remaining = resumeAt ? resumeAt - current : 0;
			var counting = remaining > 0;
			view.text = counting
				? translate('lres.auto_at', { gio: when })
				: translate('lres.due_waiting');
			view.left = counting ? fmtLeft(remaining) : '';
			return view;
		}
		view.text = offText(entry, when, view);
		return view;
	}

	// Page side
	var waiting = {}; // session id -> entry (server payload plus state)
	var shown = {}; // session id -> the .nt-resume element on screen
	var ticker = null;

	function sendToServer(message) {
		try {
			if (typeof window.NaotaWsSend === 'function') return window.NaotaWsSend(message);
		} catch (err) {}
		return false;
	}

	function statusMark(view, entry) {
		if (view.busy) return '<span class="nt-resume-spin"></span>';
		var lit = entry.state === 'scheduled' && entry.auto ? ' on' : '';
		return '<span class="nt-resume-dot' + lit + '"></span>';
	}

	function cardHtml(entry) {
		var view = describe(entry);
		var engineName = ENGINE_NAMES[entry.engine] || '';
		var locked = view.busy ? ' disabled' : '';
		var parts = [
			'<div class="nt-resume-line">',
			statusMark(view, entry),
			'<span class="nt-resume-text">' + escapeHtml(view.text) + '</span>',
			view.left ? ' <span class="nt-resume-left">(' + escapeHtml(view.left) + ')</span>' : '',
			'</div>',
		];
		if (view.showAuto) {
			parts.push(
				'<label class="nt-resume-auto"><input type="checkbox"' +
					(view.auto ? ' checked' : '') +
					locked +
					'> ',
				escapeHtml(translate('lres.auto_label')) + '</label>',
			);
		}
		if (view.showNow) {
			parts.push(
				'<div class="nt-resume-row"><button type="button" class="nt-resume-now"' + locked + '>',
				escapeHtml(translate('lres.now_btn')) + '</button>',
				engineName ? '<span class="nt-resume-eng">' + escapeHtml(engineName) + '</span>' : '',
				'</div>',
			);
		}
		return parts.join('');
	}

	function bindControls(sid, card, entry) {
		var autoBox = card.querySelector('input[type=checkbox]');
		function onAutoToggled() {
			entry.auto = !!autoBox.checked;
			entry.state = entry.auto ? 'scheduled' : 'off';
			entry.reason = entry.auto ? '' : 'off';
			redraw(sid);
			sendToServer({ action: 'resume_auto', session_id: sid, enabled: entry.auto });
		}
		function onRunNow() {
			if (!sendToServer({ action: 'resume_now', session_id: sid })) return;
			entry.state = 'running';
			redraw(sid);
		}
		if (autoBox) autoBox.addEventListener('change', onAutoToggled);
		var runNow = card.querySelector('.nt-resume-now');
		if (runNow) runNow.addEventListener('click', onRunNow);
	}

	function redraw(sid) {
		var card = shown[sid];
		var entry = waiting[sid];
		if (!card || !entry) return;
		card.innerHTML = cardHtml(entry);
		bindControls(sid, card, entry);
		startTicker();
	}

	// Refresh one counting-down card; false when it no longer counts down.
	function refreshCountdown(sid) {
		var card = shown[sid];
		var entry = waiting[sid];
		if (!card || !entry || !card.isConnected) {
			delete shown[sid];
			return false;
		}
		if (entry.state !== 'scheduled' || !entry.auto) return false;
		var view = describe(entry);
		var textEl = card.querySelector('.nt-resume-text');
		var leftEl = card.querySelector('.nt-resume-left');
		if (textEl) textEl.textContent = view.text;
		if (leftEl && view.left) leftEl.textContent = '(' + view.left + ')';
		else if (leftEl) leftEl.remove();
		return true;
	}

	function onTick() {
		// Every card is refreshed (map, not some): a stale one must still be forgotten.
		var counting = Object.keys(shown).map(refreshCountdown).indexOf(true) !== -1;
		if (counting || !ticker) return;
		clearInterval(ticker);
		ticker = null;
	}
	function startTicker() {
		ticker = ticker || setInterval(onTick, TICK_MS);
	}

	function cardIn(bubble, sid) {
		var card = bubble.querySelector('.nt-resume');
		if (card) return card;
		card = document.createElement('div');
		card.className = 'nt-resume';
		card.setAttribute('data-sid', sid);
		bubble.appendChild(card);
		return card;
	}

	function mergeLimit(entry, limit) {
		entry.engine = limit.engine || entry.engine || '';
		entry.scope = limit.scope || entry.scope || '';
		if (limit.reset_epoch) entry.resume_at = Number(limit.reset_epoch) || 0;
		if (limit.resume_at) entry.resume_at = Number(limit.resume_at) || 0;
		entry.state = entry.state || 'pending';
	}

	// Put the card into a Naota bubble (usually the error bubble just drawn).
	function attach(messageEl, sid, limit) {
		if (!messageEl || !sid) return null;
		var bubble = messageEl.querySelector('.bubble') || messageEl;
		var previous = shown[sid];
		if (previous && previous !== bubble.querySelector('.nt-resume')) {
			try {
				previous.remove();
			} catch (err) {}
		}
		var card = cardIn(bubble, sid);
		var entry = waiting[sid] || {};
		if (limit) mergeLimit(entry, limit);
		waiting[sid] = entry;
		shown[sid] = card;
		redraw(sid);
		return card;
	}

	function stopWatching(sid) {
		delete waiting[sid];
		delete shown[sid];
	}

	// A {type:"resume"} frame from the server: update the entry and redraw the card if it is showing.
	function onFrame(frame) {
		var frameSid = frame && frame.session_id;
		if (!frameSid) return;
		waiting[frameSid] = waiting[frameSid] || {};
		var entry = waiting[frameSid];
		for (var key in frame) {
			if (Object.prototype.hasOwnProperty.call(frame, key) && key !== 'type')
				entry[key] = frame[key];
		}
		redraw(frameSid);
		// The server no longer holds the entry: the card stays so the reason can be read, but it is no
		// longer tracked.
		if (frame.state === 'cancelled' || frame.state === 'gone') stopWatching(frameSid);
	}

	// The re-run just finished (turn_done): a "running" card becomes "done".
	function turnDone(sessionId) {
		var entry = waiting[sessionId];
		if (!entry || entry.state !== 'running') return;
		entry.state = 'done';
		entry.done_at = nowSeconds();
		redraw(sessionId);
		stopWatching(sessionId);
	}

	// The hello frame: the server's list of waiting entries replaces what this page remembered.
	function fromHello(entries, openSid) {
		var fresh = {};
		for (var item of entries || []) {
			if (!item || !item.session_id) continue;
			item.state = item.auto ? 'scheduled' : 'off';
			fresh[item.session_id] = item;
		}
		// A card that is "running" stays: the server dropped its entry when the re-run started, yet the
		// card must keep saying "running" until turn_done.
		for (var kept of Object.keys(waiting)) {
			if (waiting[kept].state === 'running' && !fresh[kept]) fresh[kept] = waiting[kept];
		}
		waiting = fresh;
		for (var drawn of Object.keys(shown)) {
			if (!waiting[drawn]) delete shown[drawn];
		}
		if (openSid) renderFor(openSid);
	}

	// A session just opened (F5 or picked in History): with a waiting entry, the card goes on the last
	// Naota bubble. While an entry waits the "limit reached" line is always the session's last message,
	// because sending a new message makes the server cancel the entry.
	function renderFor(sessionId) {
		if (!waiting[sessionId]) return null;
		var chatArea = document.getElementById('chatArea');
		if (!chatArea) return null;
		var existing = chatArea.querySelector('.nt-resume[data-sid="' + sessionId + '"]');
		if (existing) {
			shown[sessionId] = existing;
			redraw(sessionId);
			return existing;
		}
		var replies = chatArea.querySelectorAll('.msg.msg-naota');
		if (!replies.length) return null;
		return attach(replies[replies.length - 1], sessionId, null);
	}

	var publicApi = {
		describe: describe,
		fmtWhen: fmtWhen,
		fmtLeft: fmtLeft,
		attach: attach,
		onFrame: onFrame,
		turnDone: turnDone,
		fromHello: fromHello,
		renderFor: renderFor,
		_pending: () => waiting,
	};
	if (typeof window !== 'undefined') window.NaotaResume = publicApi;
	if (typeof module !== 'undefined' && module.exports) module.exports = publicApi;
})();
