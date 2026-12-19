// chat-goal.js: goal store for /goal plus the goal bar that sits right above the chat input.
//
// Modelled on the "Pursuing goal" strip in Codex. With one goal the bar shows it, with a clock and
// one-tap pause or delete; with several goals a counter leads the bar and opens a list. Before this
// file a goal lived in one variable, so switching chats silently killed it and nothing on screen
// said it was running.
//
// Two halves, like chat-slash.js. The pure half (create, pause, clock, store encode/decode, HTML)
// runs under node for tests/js/test_chat_goal.js. The DOM half at the bottom only runs in a page.
// This file only keeps and draws goals; running rounds and deciding the next one stays in
// chat-lenh.js, which the bar buttons reach through window.NaotaLenh.goalAct().
//
// One goal per conversation at most. A goal only advances while its chat is open, because the
// browser itself posts each round into the visible chat. Leaving the chat makes it WAIT, coming
// back resumes it. A page reload turns a running goal into a paused one: the loop lived in the
// page, so the owner presses resume to start the next round.
(function () {
	'use strict';

	var STORE_KEY = 'naota.goals.v1';
	// Past this many the oldest goal is dropped from the store: nobody tracks that many at once.
	var STORE_LIMIT = 8;

	// Must stay named tw: test_i18n finds translation keys by scanning tw(...) calls.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = require('./i18n/vi.json')[key];
			if (text == null) return key;
			return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
				var hasValue = vars && vars[name] != null;
				return hasValue ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	function clockNow(at) {
		return +at || Date.now();
	}

	function newestFirst(list) {
		return list.slice().sort(function (left, right) {
			return right.batDau - left.batDau;
		});
	}

	function belongsTo(goal, sid) {
		return goal.sid === (sid || null);
	}

	// ---------- pure helpers ----------

	var serial = 0;
	function taoMucTieu(opts, now) {
		var src = opts || {};
		var stamp = clockNow(now);
		serial += 1;
		var goal = {
			id: 'g' + stamp.toString(36) + serial,
			sid: src.sid || null,
			brain: src.brain || '',
			dk: String(src.dk || ''),
			vong: 1,
			toiDa: +src.toiDa || 5,
			left: '',
			// Owner messages typed while the goal runs; every later round carries them.
			them: [],
			state: 'running', // 'running' or 'paused'
			batDau: stamp,
			// Milliseconds run before the current stretch; the clock stands still while paused.
			daChay: 0,
			// Start of the current running stretch, 0 while paused.
			chayTu: stamp,
		};
		// Round bookkeeping below is never written to the store.
		goal.ket = null; // last round result: {marker, hoiLai} or {loi}
		goal.xongLuot = false; // the round's turn closed, next round not decided yet
		goal.tiepNgay = false; // start the next round without deciding (after resume or reload)
		goal.catNgang = false; // the running turn was cut by Stop: ignore its result
		goal.moi = false; // an owner message the round has not read yet, so "done" cannot end the goal
		return goal;
	}

	function thoiGian(goal, now) {
		if (!goal) return 0;
		var elapsed = +goal.daChay || 0;
		var running = goal.state === 'running' && goal.chayTu;
		if (running) elapsed += Math.max(0, clockNow(now) - goal.chayTu);
		return elapsed;
	}

	// Compact clock such as "3h 39m 9s", "12m 3s" or "45s"; the unit letters are the same in every UI language.
	function dinhDangThoiGian(durationMs) {
		var total = Math.max(0, Math.floor((+durationMs || 0) / 1000));
		var hours = Math.floor(total / 3600);
		var minutes = Math.floor(total / 60) % 60;
		var seconds = total % 60;
		var parts = [seconds + 's'];
		if (hours || minutes) parts.unshift(minutes + 'm');
		if (hours) parts.unshift(hours + 'h');
		return parts.join(' ');
	}

	// Pausing banks the elapsed time and stops the clock; resuming starts a new stretch.
	// Each returns false when the goal is missing or already in the target state.
	function tamDung(goal, now) {
		var canPause = Boolean(goal) && goal.state === 'running';
		if (canPause) {
			goal.daChay = thoiGian(goal, clockNow(now));
			goal.state = 'paused';
			goal.chayTu = 0;
		}
		return canPause;
	}

	function chayLai(goal, now) {
		var canResume = Boolean(goal) && goal.state === 'paused';
		if (canResume) {
			goal.chayTu = clockNow(now);
			goal.state = 'running';
		}
		return canResume;
	}

	// State as shown on screen: a running goal whose chat is not the open one is only waiting.
	function trangThaiHien(goal, sid) {
		if (!goal) return '';
		if (goal.state === 'paused') return 'paused';
		var elsewhere = goal.sid && goal.sid !== sid;
		return elsewhere ? 'waiting' : 'running';
	}

	// The goal that heads the bar: the open chat's own goal, otherwise the most recently set one.
	function chonChinh(list, sid) {
		var goals = list || [];
		if (goals.length === 0) return null;
		for (var i = 0; i < goals.length; i++) {
			if (belongsTo(goals[i], sid)) return goals[i];
		}
		return newestFirst(goals)[0];
	}

	// Decode the localStorage value. Goals that were running when the page went away come back
	// PAUSED and flagged to start the next round on resume: the last result died with the page, so
	// deciding on it again would be a guess. A goal that never got a session id is dropped.
	function tuKho(stored) {
		var parsed;
		try {
			parsed = JSON.parse(stored || '[]');
		} catch (e) {
			return [];
		}
		if (!Array.isArray(parsed)) return [];
		var restored = [];
		for (var i = 0; i < parsed.length; i++) {
			var rec = parsed[i];
			var usable =
				rec && typeof rec === 'object' && rec.id && rec.sid && String(rec.dk || '').trim();
			if (!usable) continue;
			var seed = { sid: rec.sid, brain: rec.brain, dk: rec.dk, toiDa: rec.toiDa };
			var goal = taoMucTieu(seed, +rec.batDau || Date.now());
			goal.id = String(rec.id);
			goal.vong = Math.max(1, +rec.vong || 1);
			goal.left = String(rec.left || '');
			goal.them = Array.isArray(rec.them) ? rec.them.map(String).slice(-5) : [];
			goal.daChay = Math.max(0, +rec.daChay || 0);
			goal.state = 'paused';
			goal.chayTu = 0;
			goal.tiepNgay = true;
			restored.push(goal);
		}
		return restored.slice(-STORE_LIMIT);
	}

	function veKho(list, now) {
		var stamp = clockNow(now);
		var rows = [];
		(list || []).forEach(function (goal) {
			if (!goal || !goal.sid) return;
			rows.push({
				id: goal.id,
				sid: goal.sid,
				brain: goal.brain,
				dk: goal.dk,
				vong: goal.vong,
				toiDa: goal.toiDa,
				left: goal.left,
				them: goal.them || [],
				state: goal.state,
				batDau: goal.batDau,
				daChay: thoiGian(goal, stamp),
			});
		});
		return JSON.stringify(rows);
	}

	// ---------- bar markup ----------

	function svgIcon(attrs, body) {
		return (
			'<svg width="16" height="16" viewBox="0 0 24 24" ' +
			attrs +
			' aria-hidden="true">' +
			body +
			'</svg>'
		);
	}
	// Outline icons differ only in stroke width; filled icons take their own attributes.
	function lineIcon(strokeWidth, body) {
		var attrs =
			'fill="none" stroke="currentColor" stroke-width="' +
			strokeWidth +
			'"' +
			' stroke-linecap="round" stroke-linejoin="round"';
		return svgIcon(attrs, body);
	}
	var ICONS = {
		target: lineIcon(
			'2',
			'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/>' +
				'<circle cx="12" cy="12" r="1.2" fill="currentColor"/>',
		),
		trash: lineIcon(
			'2',
			'<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/>' +
				'<path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
		),
		pause: svgIcon(
			'fill="currentColor"',
			'<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>',
		),
		play: svgIcon(
			'fill="currentColor"',
			'<path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.5-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/>',
		),
		chevron: lineIcon('2.2', '<path d="m6 15 6-6 6 6"/>'),
	};

	function stateLabel(shown) {
		if (shown === 'paused') return tw('gb.paused');
		if (shown === 'waiting') return tw('gb.waiting');
		return tw('gb.pursuing');
	}

	// A button whose title and aria-label carry the same text.
	function labelledButton(classes, attrs, label, inner) {
		var text = esc(label);
		return (
			'<button type="button" class="' +
			classes +
			'"' +
			attrs +
			' title="' +
			text +
			'" aria-label="' +
			text +
			'">' +
			inner +
			'</button>'
		);
	}

	function pauseResumeButton(goal) {
		var running = goal.state === 'running';
		var attrs = ' data-act="' + (running ? 'pause' : 'resume') + '" data-id="' + esc(goal.id) + '"';
		var label = running ? tw('gb.pause') : tw('gb.resume');
		// The trailing space in the class list is part of the rendered markup; keep it.
		return labelledButton('gb-btn ', attrs, label, running ? ICONS.pause : ICONS.play);
	}

	function deleteButton(goal) {
		var attrs = ' data-act="del" data-id="' + esc(goal.id) + '"';
		return labelledButton('gb-btn gb-del', attrs, tw('gb.del'), ICONS.trash);
	}

	function roundText(goal) {
		return esc(tw('gb.round', { v: goal.vong, n: goal.toiDa }));
	}

	function detailHtml(goal, shown) {
		var out = ['<div class="gb-detail">'];
		out.push('<div class="gb-full">' + esc(goal.dk) + '</div>');
		out.push('<div class="gb-meta">' + esc(stateLabel(shown)) + ' · ' + roundText(goal) + '</div>');
		if (goal.left)
			out.push('<div class="gb-meta">' + esc(tw('gb.left', { left: goal.left })) + '</div>');
		if (shown === 'waiting') {
			out.push('<div class="gb-meta">' + esc(tw('gb.waiting_hint')) + '</div>');
			out.push(
				'<button type="button" class="gb-open" data-act="open" data-id="' +
					esc(goal.id) +
					'">' +
					esc(tw('gb.open')) +
					'</button>',
			);
		}
		out.push('</div>');
		return out.join('');
	}

	function listItemHtml(goal, sid, now) {
		var shown = trangThaiHien(goal, sid);
		var current = belongsTo(goal, sid) ? ' gb-cur' : '';
		var clock =
			'<span data-gt="' + esc(goal.id) + '">' + dinhDangThoiGian(thoiGian(goal, now)) + '</span>';
		var meta = esc(stateLabel(shown)) + ' · ' + roundText(goal) + ' · ' + clock;
		return (
			'<div class="gb-item gb-' +
			shown +
			current +
			'">' +
			'<span class="gb-dot" aria-hidden="true"></span>' +
			'<button type="button" class="gb-item-main" data-act="open" data-id="' +
			esc(goal.id) +
			'">' +
			'<span class="gb-item-txt">' +
			esc(goal.dk) +
			'</span>' +
			'<span class="gb-item-meta">' +
			meta +
			'</span></button>' +
			pauseResumeButton(goal) +
			deleteButton(goal) +
			'</div>'
		);
	}

	function popupHtml(list, sid, now) {
		var title = esc(tw('gb.list_title'));
		var items = newestFirst(list).map(function (goal) {
			return listItemHtml(goal, sid, now);
		});
		return (
			'<div class="gb-pop" role="dialog" aria-label="' +
			title +
			'">' +
			'<div class="gb-pop-head">' +
			title +
			'</div>' +
			items.join('') +
			'</div>'
		);
	}

	// view = {mo: detail panel open, xo: goal list dropped down}. No goals gives an empty string.
	function barHtml(list, sid, now, view) {
		var goals = list || [];
		var flags = view || {};
		var head = chonChinh(goals, sid);
		if (!head) return '';
		var stamp = clockNow(now);
		var shown = trangThaiHien(head, sid);
		var count = goals.length;
		var headId = esc(head.id);
		var expanded = flags.mo ? 'true' : 'false';

		var row = ['<div class="gb-row gb-' + shown + '">'];
		if (count > 1) {
			var listLabel = esc(tw('gb.list', { n: count }));
			row.push(
				'<button type="button" class="gb-count" data-act="list" aria-haspopup="true" aria-expanded="' +
					(flags.xo ? 'true' : 'false') +
					'" title="' +
					listLabel +
					'" aria-label="' +
					listLabel +
					'">' +
					count +
					'</button>',
			);
		}
		row.push('<span class="gb-ic">' + ICONS.target + '</span>');
		row.push(
			'<button type="button" class="gb-main" data-act="' +
				(shown === 'waiting' ? 'open' : 'expand') +
				'" data-id="' +
				headId +
				'" aria-expanded="' +
				expanded +
				'">' +
				'<span class="gb-lbl">' +
				esc(stateLabel(shown)) +
				'</span>' +
				'<span class="gb-txt">' +
				esc(head.dk) +
				'</span></button>',
		);
		row.push(
			'<span class="gb-time" data-gt="' +
				headId +
				'">' +
				dinhDangThoiGian(thoiGian(head, stamp)) +
				'</span>',
		);
		row.push(deleteButton(head) + pauseResumeButton(head));
		var toggleLabel = esc(flags.mo ? tw('gb.collapse') : tw('gb.expand'));
		row.push(
			'<button type="button" class="gb-btn gb-exp" data-act="expand" data-id="' +
				headId +
				'" aria-expanded="' +
				expanded +
				'" title="' +
				toggleLabel +
				'" aria-label="' +
				toggleLabel +
				'">' +
				ICONS.chevron +
				'</button>',
		);
		row.push('</div>');

		var html = row.join('');
		if (flags.mo) html += detailHtml(head, shown);
		if (flags.xo && count > 1) html += popupHtml(goals, sid, stamp);
		return html;
	}

	// ---------- store, shared by the page and node ----------
	var goals = [];
	var listeners = [];

	function loadStore() {
		try {
			goals = tuKho(localStorage.getItem(STORE_KEY));
		} catch (e) {
			goals = [];
		}
	}

	function persist() {
		try {
			localStorage.setItem(STORE_KEY, veKho(goals));
		} catch (e) {
			// private mode or node: nothing to persist to
		}
		listeners.forEach(function (listener) {
			try {
				listener();
			} catch (e) {
				// one broken listener must not stop the others
			}
		});
	}

	function findBy(field, value) {
		for (var i = 0; i < goals.length; i++) {
			if (goals[i][field] === value) return goals[i];
		}
		return null;
	}

	// Public surface. The pure helpers are exported under their own function names.
	var api = { KHO_KEY: STORE_KEY };
	[
		taoMucTieu,
		thoiGian,
		dinhDangThoiGian,
		tamDung,
		chayLai,
		trangThaiHien,
		chonChinh,
		tuKho,
		veKho,
		barHtml,
	].forEach(function (fn) {
		api[fn.name] = fn;
	});
	Object.assign(api, {
		ds: function () {
			return goals.slice();
		},
		theoSid: function (sid) {
			return findBy('sid', sid || null);
		},
		theoId: function (id) {
			return findBy('id', id);
		},
		them: function (opts, now) {
			var goal = taoMucTieu(opts, now);
			var kept = goals.filter(function (other) {
				return other.sid !== goal.sid;
			});
			kept.push(goal);
			goals = kept.length > STORE_LIMIT ? kept.slice(-STORE_LIMIT) : kept;
			persist();
			return goal;
		},
		xoa: function (id) {
			goals = goals.filter(function (goal) {
				return goal.id !== id;
			});
			persist();
		},
		luu: persist,
		doc: loadStore,
		nghe: function (listener) {
			listeners.push(listener);
		},
		_datLai: function () {
			goals = [];
			listeners = [];
		},
	});

	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined' || typeof document === 'undefined') return;
	window.NaotaGoals = api;
	loadStore();

	// ---------- bar wiring, page only ----------
	var view = { mo: false, xo: false };
	var ticker = null;

	function fromSessions(method, fallback) {
		var sessions = window.NaotaSessions;
		try {
			return (sessions && sessions[method]()) || fallback;
		} catch (e) {
			return fallback;
		}
	}

	// Goals of another brain stay hidden: from the current brain their chat cannot be opened.
	function visibleGoals() {
		var brain = fromSessions('brain', '');
		return goals.filter(function (goal) {
			return !goal.brain || !brain || goal.brain === brain;
		});
	}

	function render() {
		var host = document.getElementById('goalBar');
		if (host === null) return;
		var shown = visibleGoals();
		if (shown.length < 2) view.xo = false;
		var markup = barHtml(shown, fromSessions('current', null), Date.now(), view);
		host.innerHTML = markup;
		host.hidden = markup === '';
		if (ticker) {
			clearInterval(ticker);
			ticker = null;
		}
		var anyRunning = shown.some(function (goal) {
			return goal.state === 'running';
		});
		if (anyRunning) ticker = setInterval(tick, 1000);
	}

	// Once a second only the clock text changes; rebuilding the bar would steal focus from a button.
	function tick() {
		var at = Date.now();
		var clocks = document.querySelectorAll('#goalBar [data-gt]');
		Array.prototype.forEach.call(clocks, function (el) {
			var goal = api.theoId(el.getAttribute('data-gt'));
			if (goal) el.textContent = dinhDangThoiGian(thoiGian(goal, at));
		});
	}

	function closeList() {
		if (!view.xo) return;
		view.xo = false;
		render();
	}

	function onBarClick(ev) {
		var btn = ev.target.closest('[data-act]');
		if (!btn) return;
		var action = btn.getAttribute('data-act');
		if (action === 'list' || action === 'expand') {
			var flag = action === 'list' ? 'xo' : 'mo';
			view[flag] = !view[flag];
			render();
			return;
		}
		view.xo = false;
		var lenh = window.NaotaLenh;
		if (lenh && lenh.goalAct) lenh.goalAct(action, btn.getAttribute('data-id'));
		render();
	}

	api.ve = render;
	listeners.push(render);

	function attach() {
		var bar = document.getElementById('goalBar');
		if (!bar) return;
		bar.addEventListener('click', onBarClick);
		// A click elsewhere folds the list, like the model picker. The click's path is checked rather
		// than e.target: a click inside the bar re-renders it at once, so the pressed button has
		// already left the DOM and contains() would say false.
		document.addEventListener('click', function (ev) {
			var trail = ev.composedPath ? ev.composedPath() : [ev.target];
			if (trail.indexOf(bar) < 0) closeList();
		});
		document.addEventListener('keydown', function (ev) {
			if (ev.key === 'Escape') closeList();
		});
		window.addEventListener('naota:sessions-changed', render);
		window.addEventListener('naota:i18n', render);
		render();
	}

	if (document.getElementById('goalBar')) attach();
	else document.addEventListener('DOMContentLoaded', attach);
})();
