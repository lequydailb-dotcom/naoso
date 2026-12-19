/* Date range picker used by the Chatbot page, laid out like the familiar one: quick ranges down
 * the left (today, yesterday, last 7 / 30 / 90 days, last month, week to date, month to date), two
 * months on the right under the chosen from and to dates, and Close / Apply along the bottom.
 * Weeks begin on Monday. Phones get a single month.
 *
 * A range is either {preset}, a quick range worked out again on every use (so "last 7 days"
 * follows the calendar), or {from, to} ("YYYY-MM-DD", both ends included) picked on the calendar.
 * The pure helpers (`resolve`, `label`, `monthCells`, `iso`) are exported for node tests; `open`
 * shows the popover. Translation keys live under `dr.*`. */
(function () {
	'use strict';

	const PRESETS = ['today', 'yesterday', 'd7', 'd30', 'd90', 'last_month', 'week', 'month'];
	// Every key written in full, so the i18n scan finds each one.
	const PRESET_KEYS = {
		all: 'dr.p_all',
		today: 'dr.p_today',
		yesterday: 'dr.p_yesterday',
		d7: 'dr.p_d7',
		d30: 'dr.p_d30',
		d90: 'dr.p_d90',
		last_month: 'dr.p_last_month',
		week: 'dr.p_week',
		month: 'dr.p_month',
	};
	const WEEKDAY_KEYS = ['dr.w1', 'dr.w2', 'dr.w3', 'dr.w4', 'dr.w5', 'dr.w6', 'dr.w7'];
	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	const tr = (key, vars) => window.t(key, vars);
	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const twoDigits = (n) => (n < 10 ? '0' : '') + n;

	const iso = (day) =>
		[day.getFullYear(), twoDigits(day.getMonth() + 1), twoDigits(day.getDate())].join('-');

	const parseIso = (text) => {
		const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(text || ''));
		return parts && new Date(+parts[1], +parts[2] - 1, +parts[3]);
	};

	const shift = (day, by) => new Date(day.getFullYear(), day.getMonth(), day.getDate() + by);
	// Days since the Monday that opens this day's week.
	const sinceMonday = (day) => (day.getDay() + 6) % 7;

	function dayMonthYear(text) {
		const day = parseIso(text);
		if (!day) return '';
		return twoDigits(day.getDate()) + '/' + twoDigits(day.getMonth() + 1) + '/' + day.getFullYear();
	}

	// Start of each quick range, given today at midnight; every range except two ends today.
	const RANGE_STARTS = {
		today: (d) => d,
		d7: (d) => shift(d, -6),
		d30: (d) => shift(d, -29),
		d90: (d) => shift(d, -89),
		week: (d) => shift(d, -sinceMonday(d)),
		month: (d) => new Date(d.getFullYear(), d.getMonth(), 1),
	};

	// Quick range `preset` on the day `now` (a Date) as {from, to}; null for an unknown name.
	function resolve(name, now) {
		const day = now
			? new Date(now.getFullYear(), now.getMonth(), now.getDate())
			: new Date(new Date().setHours(0, 0, 0, 0));
		if (name === 'yesterday') {
			const before = iso(shift(day, -1));
			return { from: before, to: before };
		}
		if (name === 'last_month') {
			const first = new Date(day.getFullYear(), day.getMonth() - 1, 1);
			return { from: iso(first), to: iso(new Date(day.getFullYear(), day.getMonth(), 0)) };
		}
		const startOf = Object.prototype.hasOwnProperty.call(RANGE_STARTS, name) && RANGE_STARTS[name];
		return startOf ? { from: iso(startOf(day)), to: iso(day) } : null;
	}

	// The days a range covers right now: a preset is worked out, picked days come back unchanged.
	function dates(range, now) {
		if (!range) return null;
		if (range.preset) return resolve(range.preset, now);
		const complete = range.from && range.to;
		return complete ? { from: range.from, to: range.to } : null;
	}

	function label(range) {
		if (range && range.preset && PRESETS.includes(range.preset))
			return tr(PRESET_KEYS[range.preset]);
		if (!range || !range.from || !range.to) return tr('dr.all');
		const start = dayMonthYear(range.from);
		return range.from === range.to ? start : start + ' - ' + dayMonthYear(range.to);
	}

	// A month as 42 cells (six Monday-first weeks) of {iso, day, out}; `out` flags days that belong
	// to the month before or after.
	function monthCells(year, monthIndex) {
		const first = new Date(year, monthIndex, 1);
		const gridStart = shift(first, -sinceMonday(first));
		return Array.from({ length: 42 }, (_unused, index) => {
			const day = shift(gridStart, index);
			return { iso: iso(day), day: day.getDate(), out: day.getMonth() !== monthIndex };
		});
	}

	// ---- the popover ----
	let current = null;

	function close() {
		const shown = current;
		if (!shown) return;
		current = null;
		shown.el.remove();
		document.removeEventListener('mousedown', shown.outside, true);
		document.removeEventListener('keydown', shown.key, true);
		if (shown.anchor && shown.anchor.focus) shown.anchor.focus();
	}

	const button = (cls, attrs, inner) =>
		'<button type="button" class="' + cls + '"' + attrs + '>' + inner + '</button>';
	const navButton = (step, key, glyph) =>
		button('dr-nav', ' data-n="' + step + '" aria-label="' + escapeHtml(tr(key)) + '"', glyph);
	const EMPTY_PAIR = '<span></span><span></span>';

	// `anchor`: the button the picker hangs under. `cur`: the range in use. `onApply(range)`.
	// `opts.all`: also offer "Any time".
	function open(anchor, cur, onApply, opts) {
		close(); // only one picker at a time
		const withAll = Boolean((opts || {}).all);
		const now = new Date();
		const initial = dates(cur, now) || resolve('d7', now);
		const shownMonth = parseIso(initial.to) || now;
		const state = {
			preset: (cur && cur.preset) || (!cur && withAll ? 'all' : ''),
			from: initial.from,
			to: initial.to,
			year: shownMonth.getFullYear(),
			// The LEFT month of the pair: one before the month that holds the end date.
			month: shownMonth.getMonth() - 1,
		};
		if (cur === null && withAll) state.from = state.to = '';
		const el = document.createElement('div');
		el.className = 'dr-pop';
		el.setAttribute('role', 'dialog');
		el.setAttribute('aria-label', tr('dr.title'));
		document.body.append(el);
		const phone = Boolean(window.matchMedia) && window.matchMedia('(max-width: 640px)').matches;
		const today = iso(now);

		function dayButton(cell) {
			const start = state.from;
			const end = state.to || state.from;
			const edge = Boolean(start) && (cell.iso === start || cell.iso === end);
			let cls = 'dr-d';
			if (cell.out) cls += ' out';
			if (start && cell.iso >= start && cell.iso <= end) cls += ' in';
			if (edge) cls += ' edge';
			if (cell.iso === today) cls += ' now';
			const extra =
				' data-d="' +
				cell.iso +
				'" aria-pressed="' +
				(edge && !cell.out) +
				'"' +
				(cell.iso > today ? ' disabled' : '');
			return button(cls, extra, cell.day);
		}

		function drawMonth(year, month, arrows) {
			const first = new Date(year, month, 1);
			const back = arrows.startsWith('l')
				? navButton(-12, 'dr.prev_y', '«') + navButton(-1, 'dr.prev_m', '‹')
				: EMPTY_PAIR;
			const forward = arrows.endsWith('r')
				? navButton(1, 'dr.next_m', '›') + navButton(12, 'dr.next_y', '»')
				: EMPTY_PAIR;
			const title = tr('dr.month', { m: first.getMonth() + 1, y: first.getFullYear() });
			const weekdays = WEEKDAY_KEYS.map(
				(key) => '<span class="dr-wd">' + escapeHtml(tr(key)) + '</span>',
			);
			const days = monthCells(first.getFullYear(), first.getMonth()).map(dayButton);
			return (
				'<div class="dr-m"><div class="dr-mh">' +
				back +
				'<b>' +
				escapeHtml(title) +
				'</b>' +
				forward +
				'</div><div class="dr-grid">' +
				weekdays.join('') +
				days.join('') +
				'</div></div>'
			);
		}

		function quickRanges() {
			const names = withAll ? ['all', ...PRESETS] : PRESETS;
			return names
				.map((name) => {
					const cls = state.preset === name ? 'dr-p on' : 'dr-p';
					return button(cls, ' data-p="' + name + '"', escapeHtml(tr(PRESET_KEYS[name])));
				})
				.join('');
		}

		function paint() {
			const { year, month } = state;
			const calendars = phone
				? drawMonth(year, month + 1, 'lr')
				: drawMonth(year, month, 'l') + drawMonth(year, month + 1, 'r');
			const fromText = state.from ? dayMonthYear(state.from) : tr('dr.from');
			const toText = state.to ? dayMonthYear(state.to) : tr('dr.to');
			const hint = state.from && !state.to ? tr('dr.pick_end') : '';
			const canApply = state.preset || (state.from && state.to) ? '' : ' disabled';
			el.innerHTML =
				'<div class="dr-body"><div class="dr-pre">' +
				quickRanges() +
				'</div><div class="dr-cal">' +
				'<div class="dr-top"><span class="dr-in">' +
				escapeHtml(fromText) +
				'</span>' +
				'<span aria-hidden="true">→</span><span class="dr-in">' +
				escapeHtml(toText) +
				'</span></div>' +
				'<div class="dr-ms">' +
				calendars +
				'</div></div></div>' +
				'<div class="dr-ft"><span class="dr-hint">' +
				escapeHtml(hint) +
				'</span>' +
				button('s-btn-ghost dr-close', '', escapeHtml(tr('dr.close'))) +
				button('s-btn dr-apply', canApply, escapeHtml(tr('dr.apply'))) +
				'</div>';
			position();
		}

		// Under the anchor, kept 8px inside the window; lifted above the bottom edge when too tall.
		function position() {
			const box = anchor.getBoundingClientRect();
			const left = Math.min(box.left, window.innerWidth - el.offsetWidth - 8);
			let top = box.bottom + 6;
			if (top + el.offsetHeight > window.innerHeight - 8) {
				top = Math.max(8, window.innerHeight - el.offsetHeight - 8);
			}
			el.style.left = Math.max(8, left) + 'px';
			el.style.top = top + 'px';
		}

		// The three handlers below only change `state`; the click handler repaints afterwards.
		function choosePreset(name) {
			state.preset = name;
			const span = name === 'all' ? null : resolve(name, now);
			state.from = span ? span.from : '';
			state.to = span ? span.to : '';
			const end = span && parseIso(span.to);
			if (end) [state.year, state.month] = [end.getFullYear(), end.getMonth() - 1];
		}

		function turnPages(step) {
			const target = new Date(state.year, state.month + step, 1);
			[state.year, state.month] = [target.getFullYear(), target.getMonth()];
		}

		// First click sets the start; the second sets the end, swapping the two when it comes first.
		function chooseDay(day) {
			state.preset = '';
			if (!state.from || state.to) {
				state.from = day;
				state.to = '';
			} else if (day < state.from) {
				state.to = state.from;
				state.from = day;
			} else state.to = day;
		}

		function apply() {
			let picked = { from: state.from, to: state.to };
			if (state.preset) picked = state.preset === 'all' ? null : { preset: state.preset };
			close();
			onApply(picked);
		}

		el.addEventListener('click', (event) => {
			const hit = event.target.closest && event.target.closest('button');
			if (!hit || hit.disabled) return;
			const data = hit.dataset;
			const edit =
				(data.p && (() => choosePreset(data.p))) ||
				(data.n && (() => turnPages(+data.n))) ||
				(data.d && (() => chooseDay(data.d)));
			if (!edit) {
				if (hit.classList.contains('dr-close')) close();
				else if (hit.classList.contains('dr-apply')) apply();
				return;
			}
			edit();
			paint();
			// Keep the keyboard on the day just clicked, now redrawn.
			const again = data.d && el.querySelector('.dr-d:not(.out)[data-d="' + data.d + '"]');
			if (again) again.focus();
		});
		const outside = (event) => {
			if (!el.contains(event.target) && !anchor.contains(event.target)) close();
		};
		const key = (event) => {
			if (event.key !== 'Escape') return;
			event.stopPropagation();
			close();
		};
		document.addEventListener('mousedown', outside, true);
		document.addEventListener('keydown', key, true);
		current = { el, anchor, outside, key };
		paint();
		const focusFirst = el.querySelector('.dr-p.on') || el.querySelector('.dr-p');
		if (focusFirst) focusFirst.focus();
	}

	window.NaotaDateRange = { PRESETS, resolve, dates, label, monthCells, iso, open, close };
})();
