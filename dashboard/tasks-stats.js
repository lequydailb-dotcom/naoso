/* The "Stats" list at the end of both Tasks tabs.
 *
 * "My tasks" shows what the owner finished in the period: per day, a 12-week map, the hours they
 * finish most, habits, projects and the tasks they keep postponing. "Naota's tasks" shows how much
 * of the work Naota carried beside the owner, the time it handed back (minutes per kind of job,
 * editable; time only, never money), what it did, which assistant did it, when, how reliably, and
 * what it could take on next.
 *
 * Data comes from GET /tasks/stats?brain&from&to (server/task_stats.py). The period is picked with
 * the shared date range control (date-range.js, as on the Chatbot stats) and remembered in this
 * browser. tasks.js calls `html(ctx)` on every render; answers are cached per brain and period,
 * so the 3-second redraws neither refetch nor flicker. The pure helpers (`fmtHours`, `bestDay`,
 * `goldWindow`, `deltaPct`) are exported for node tests. */
(function () {
	'use strict';

	const RANGE_KEY = 'naota.nv.range';
	const FRESH_MS = 60000;
	const inFlight = {};
	let answers = {};
	let editingMinutes = false;

	const hasWindow = () => typeof window !== 'undefined';

	function say(key, vars) {
		const text = hasWindow() && window.t ? window.t(key, vars) : key;
		if (!vars) return text;
		const own = (name) => Object.prototype.hasOwnProperty.call(vars, name);
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			own(name) ? String(vars[name]) : whole,
		);
	}
	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const icon = (name, cls) =>
		hasWindow() && window.ic ? window.ic(name, cls ? { cls } : undefined) : '';

	function formatNumber(value, digits) {
		try {
			const options = { maximumFractionDigits: digits || 0 };
			return new Intl.NumberFormat(say('nv.sta.locale'), options).format(value);
		} catch (err) {
			return String(value);
		}
	}

	const WEEKDAYS = [
		'nv.wd.sun',
		'nv.wd.mon',
		'nv.wd.tue',
		'nv.wd.wed',
		'nv.wd.thu',
		'nv.wd.fri',
		'nv.wd.sat',
	];
	const LOGO = '<img class="ts-logo" src="/static/logo.svg" alt="" aria-hidden="true">';
	const noon = (iso) => new Date(iso + 'T12:00:00');
	const highest = (values) => Math.max(...values, 1);

	// ---- Pure helpers ------------------------------------------------------------------------
	const countThings = (n) => say(Number(n) === 1 ? 'nv.sta.one_thing' : 'nv.sta.n_things', { n });

	function fmtHours(min) {
		if (min < 60) return say('nv.sta.minutes', { n: Math.round(min) });
		return say('nv.sta.hours', { n: formatNumber(min / 60, 1) });
	}

	const deltaPct = (cur, prev) => (prev ? Math.round(((cur - prev) * 100) / prev) : null);

	// Everything finished on one day of by_day {iso: {task, habit, appt}}.
	const finishedOn = (entry) => (entry.task || 0) + (entry.habit || 0) + (entry.appt || 0);

	// The weekday with the most finished things -> {wd, n}, or null below two.
	function bestDay(byDay) {
		const perWeekday = new Array(7).fill(0);
		const days = byDay || {};
		for (const iso of Object.keys(days)) perWeekday[noon(iso).getDay()] += finishedOn(days[iso]);
		let weekday = -1;
		let most = 0;
		perWeekday.forEach((count, index) => {
			if (count > most) {
				most = count;
				weekday = index;
			}
		});
		return weekday >= 0 && most >= 2 ? { wd: weekday, n: most } : null;
	}

	// Start of the two back-to-back hours with the most finished things, or -1 below three.
	function goldWindow(hours) {
		let start = -1;
		let most = 0;
		for (let hour = 0; hour < 23; hour++) {
			const pair = (hours[hour] || 0) + (hours[hour + 1] || 0);
			if (pair > most) {
				most = pair;
				start = hour;
			}
		}
		return most >= 3 ? start : -1;
	}

	// ---- Period --------------------------------------------------------------------------------
	function storedRange() {
		let saved;
		try {
			saved = JSON.parse(window.localStorage.getItem(RANGE_KEY) || 'null');
		} catch (err) {
			saved = null;
		}
		const usable = saved && (saved.preset || (saved.from && saved.to));
		return usable ? saved : { preset: 'd7' };
	}
	const pickerApi = () => window.NaotaDateRange;
	const periodDates = (period) => (pickerApi() ? pickerApi().dates(period) : null);
	const periodLabel = (period) => (pickerApi() ? pickerApi().label(period) : '');
	const dmy = (iso) => (iso ? `${iso.slice(8, 10)}/${iso.slice(5, 7)}/${iso.slice(0, 4)}` : '');

	// ---- Data --------------------------------------------------------------------------------
	function cacheKey(ctx) {
		const span = periodDates(storedRange()) || {};
		return [ctx.brain, span.from, span.to].join('|');
	}

	function load(ctx, force) {
		const slot = cacheKey(ctx);
		const span = periodDates(storedRange());
		const fresh = answers[slot] && Date.now() - answers[slot].at < FRESH_MS;
		if (!span || inFlight[slot] || (!force && fresh)) return;
		inFlight[slot] = true;
		const keep = (data) => {
			answers[slot] = { at: Date.now(), data };
		};
		const query = `brain=${encodeURIComponent(ctx.brain)}&from=${span.from}&to=${span.to}`;
		fetch('/tasks/stats?' + query)
			.then((res) => res.json())
			.then(keep)
			.catch((err) => keep({ ok: false, error: String(err) }))
			.then(() => {
				inFlight[slot] = false;
				if (ctx.redraw) ctx.redraw();
			});
	}

	// ---- Building blocks ----------------------------------------------------------------------
	const card = (cls, inner) => `<section class="ts-card${cls ? ' ' + cls : ''}">${inner}</section>`;
	const heading = (text, extra) => `<div class="ts-h"><h3>${esc(text)}</h3>${extra || ''}</div>`;
	const note = (key) => `<p class="ts-note">${esc(say(key))}</p>`;
	const noteSpan = (key) => `<span class="ts-note">${esc(say(key))}</span>`;
	const legendItem = (cls, text) => `<span class="ts-lg"><i class="${cls}"></i>${text}</span>`;

	function chip(cur, prev, unitKey, lowerBetter) {
		if (prev == null) return '';
		const change = cur - prev;
		if (!change) return `<span class="ts-chip">${esc(say('nv.sta.same_prev'))}</span>`;
		const better = lowerBetter ? change < 0 : change > 0;
		const amount = say(unitKey, { n: Math.abs(change) });
		const text = say(change > 0 ? 'nv.sta.more_prev' : 'nv.sta.less_prev', { n: amount });
		return `<span class="ts-chip ${better ? 'good' : 'bad'}">${esc(text)}</span>`;
	}

	function tile(lbl, value, sub, cls) {
		return (
			`<div class="ts-tile"><span class="ts-tl">${esc(lbl)}</span>` +
			`<b class="${cls || ''}">${esc(value)}</b><span class="ts-ts">${esc(sub || '')}</span></div>`
		);
	}

	function bars(list, max, cls) {
		const scale = Math.max(1, max);
		const columns = list
			.map((bar) => {
				const shown = bar.top != null && bar.top !== '';
				const value = shown ? `<span class="ts-bv">${esc(bar.top)}</span>` : '';
				const stack = bar.parts
					.map(
						([part, size]) =>
							`<i class="${part}" style="height:${Math.round((size * 150) / scale)}px"></i>`,
					)
					.join('');
				return `<div class="ts-bar" title="${esc(bar.tip || '')}">${value}<div class="ts-stack">${stack}</div></div>`;
			})
			.join('');
		const labels = list
			.map((bar) => `<span class="${bar.hot ? 'hot' : ''}">${esc(bar.x)}</span>`)
			.join('');
		return `<div class="ts-bars ${cls || ''}">${columns}</div><div class="ts-xl">${labels}</div>`;
	}

	function daysOf(from, to) {
		const list = [];
		const cursor = noon(from);
		const last = noon(to);
		const pad = (n) => String(n).padStart(2, '0');
		while (cursor <= last && list.length < 400) {
			list.push(`${cursor.getFullYear()}-${pad(cursor.getMonth() + 1)}-${pad(cursor.getDate())}`);
			cursor.setDate(cursor.getDate() + 1);
		}
		return list;
	}

	// ---- "My tasks" ------------------------------------------------------------------------------
	function mineHero(d, me, best) {
		const spark = d.weeks.map((week) => week.me);
		const top = highest(spark);
		const points = spark
			.map((v, i) => `${6 + i * 30},${60 - Math.round((v * 52) / top)}`)
			.join(' ');
		const weeksLabel = esc(say('nv.sta.weeks8'));
		const left =
			'<div class="ts-hero-l">' +
			`<span class="ts-tl">${esc(say('nv.sta.me_done_in', { p: periodLabel(storedRange()) }))}</span>` +
			`<div class="ts-big"><b>${formatNumber(me.done)}</b><span>${esc(say('nv.sta.things'))}</span></div>` +
			chip(me.done, me.prev_done, 'nv.sta.n_things') +
			'</div>';
		const sparkline =
			`<div class="ts-spark"><span class="ts-tl">${weeksLabel}</span>` +
			`<svg viewBox="0 0 222 64" role="img" aria-label="${weeksLabel}"><polyline points="${points}"/></svg></div>`;
		let saying;
		if (best) saying = say('nv.sta.say_best', { day: say(WEEKDAYS[best.wd]), n: best.n });
		else saying = me.done ? say('nv.sta.say_keep') : say('nv.sta.say_start');
		const talk = `${LOGO}<div><span class="ts-kicker">${esc(say('nv.sta.naota_says'))}</span><p>${esc(saying)}</p></div>`;
		return `<div class="ts-grid2 wide">${card('ts-hero', left + sparkline)}${card('ts-talk', talk)}</div>`;
	}

	function mineTiles(me) {
		const [habitsDone, habitsDue] = me.habits.reduce(
			(sum, habit) => [sum[0] + habit.done, sum[1] + habit.sched],
			[0, 0],
		);
		const known = me.on_time != null;
		let onTimeSub = '';
		if (known && me.prev_on_time != null) {
			const shift = me.on_time - me.prev_on_time;
			onTimeSub = say('nv.sta.pts_prev', { n: (shift >= 0 ? '+' : '') + shift });
		}
		return (
			'<div class="ts-tiles">' +
			tile(
				say('nv.sta.on_time'),
				known ? me.on_time + '%' : '-',
				onTimeSub,
				me.on_time >= 80 ? 'ok' : '',
			) +
			tile(
				say('nv.sta.overdue'),
				formatNumber(me.overdue),
				me.overdue ? say('nv.sta.overdue_sub') : say('nv.sta.overdue_none'),
				me.overdue ? 'warn' : 'ok',
			) +
			tile(
				say('nv.sta.habits30'),
				habitsDue ? habitsDone + '/' + habitsDue : '-',
				habitsDue
					? say('nv.sta.pct_sessions', { n: Math.round((habitsDone * 100) / habitsDue) })
					: say('nv.sta.no_habits'),
				'me',
			) +
			tile(
				say('nv.sta.appts'),
				formatNumber(me.appts),
				me.naota_ticks ? say('nv.sta.naota_ticks', { n: me.naota_ticks }) : '',
				'blue',
			) +
			'</div>'
		);
	}

	// Per day up to 31 days, per week beyond that.
	function periodBars(d, me, best) {
		const span = d.range.days;
		if (span > 31) {
			return d.weeks.map((week) => ({
				x: week.from.slice(8, 10) + '/' + week.from.slice(5, 7),
				parts: [['c-task', week.me]],
				top: week.me,
				tip: dmy(week.from) + ' - ' + dmy(week.to),
			}));
		}
		const long = span > 14;
		return daysOf(d.range.from, d.range.to).map((iso) => {
			const entry = me.by_day[iso] || {};
			const day = noon(iso);
			const total = finishedOn(entry);
			let x;
			if (span <= 8) x = say(WEEKDAYS[day.getDay()]);
			else x = !long || day.getDate() % 5 === 1 ? String(day.getDate()) : '';
			return {
				x,
				parts: [
					['c-task', entry.task || 0],
					['c-hab', entry.habit || 0],
					['c-appt', entry.appt || 0],
				],
				top: long && !total ? '' : total,
				tip: dmy(iso) + ': ' + total,
				hot: best && day.getDay() === best.wd && span <= 8,
			};
		});
	}

	function heatCard(me) {
		const padding = (noon(me.heat[0].d).getDay() + 6) % 7;
		const top = highest(me.heat.map((cell) => cell.n));
		let cells = '<span class="ts-hc none"></span>'.repeat(padding);
		for (const cell of me.heat) {
			const level = cell.n ? Math.min(4, Math.ceil((cell.n * 4) / top)) : 0;
			cells += `<span class="ts-hc l${level}" title="${esc(dmy(cell.d) + ': ' + cell.n)}"></span>`;
		}
		const activeDays = me.heat.filter((cell) => cell.n).length;
		const scale = [0, 1, 2, 3, 4].map((level) => `<i class="ts-hc l${level}"></i>`).join('');
		return card(
			'',
			heading(say('nv.sta.map')) +
				note('nv.sta.map_sub') +
				`<div class="ts-heat">${cells}</div>` +
				`<div class="ts-heatl">${esc(say('nv.sta.less'))}${scale}${esc(say('nv.sta.more'))}` +
				`<span class="ts-grow"></span>${esc(say('nv.sta.active_days', { n: activeDays }))}</div>`,
		);
	}

	function goldCard(me) {
		const bestStart = goldWindow(me.gold);
		const shownHours = [];
		let top = 1;
		for (let hour = 6; hour < 24; hour++) {
			shownHours.push(hour);
			top = Math.max(top, me.gold[hour] || 0);
		}
		const columns = shownHours
			.map((hour) => {
				const count = me.gold[hour] || 0;
				const hot = bestStart >= 0 && (hour === bestStart || hour === bestStart + 1);
				const height = Math.max(4, Math.round((count * 110) / top));
				return (
					`<div class="ts-bar" title="${hour}h: ${count}"><div class="ts-stack">` +
					`<i class="${hot ? 'c-hot' : 'c-soft'}" style="height:${height}px"></i></div></div>`
				);
			})
			.join('');
		const axis =
			'<div class="ts-xl sparse"><span>6h</span><span>12h</span><span>18h</span><span>23h</span></div>';
		const tip =
			bestStart >= 0
				? `<div class="ts-tip">${esc(say('nv.sta.gold_tip', { a: bestStart, b: bestStart + 2 }))}</div>`
				: '';
		return card(
			'',
			heading(say('nv.sta.gold')) +
				note('nv.sta.gold_sub') +
				`<div class="ts-bars thin">${columns}</div>` +
				axis +
				tip,
		);
	}

	function habitRow(habit) {
		const rate = habit.rate == null ? 0 : habit.rate;
		let tone = 'low';
		if (habit.frozen) tone = 'ice';
		else if (rate >= 80) tone = 'ok';
		else if (rate >= 50) tone = 'mid';
		const status = habit.frozen ? say('nv.sta.frozen') : say('nv.sta.streak', { n: habit.cur });
		return (
			'<div class="ts-row"><div class="ts-rh">' +
			icon('flame', habit.frozen ? 'c-ice' : 'c-habit') +
			`<span class="ts-rt">${esc(habit.title)}</span><span class="ts-note">${esc(status)}</span>` +
			`<b class="${tone}">${habit.rate == null ? '-' : rate + '%'}</b></div>` +
			`<div class="ts-meter"><i class="${tone}" style="width:${rate}%"></i></div></div>`
		);
	}

	function projectRow(project) {
		const done = Math.round((project.done * 100) / Math.max(1, project.total));
		const color = esc(project.color || '#888');
		const progress = esc(say('nv.sta.of', { a: project.done, b: project.total }));
		return (
			`<div class="ts-row"><div class="ts-rh"><i class="ts-dot" style="background:${color}"></i>` +
			`<span class="ts-rt">${esc(project.name)}</span><span class="ts-note">${progress}</span></div>` +
			`<div class="ts-meter"><i style="width:${done}%;background:${color}"></i></div></div>`
		);
	}

	const giveButton = (id, extra) =>
		`<button type="button" class="nv-btn sm ${extra}ts-ai" data-act="st-give" data-id="m:${esc(id)}">` +
		`${esc(say('nv.a.tonaota'))}</button>`;

	function movedRow(task) {
		return (
			`<div class="ts-moved"><b>${esc(say('nv.sta.times', { n: task.moves }))}</b>` +
			`<span class="ts-rt">${esc(task.title)}</span>${giveButton(task.id, '')}</div>`
		);
	}

	const listOr = (items, render, emptyKey) =>
		items.length ? items.map(render).join('') : note(emptyKey);

	function mineHtml(d) {
		const me = d.me;
		const best = bestDay(me.by_day);
		const columns = periodBars(d, me, best);
		const legend =
			legendItem('c-task', esc(say('nv.sta.k_task'))) +
			legendItem('c-hab', esc(say('nv.sta.k_habit'))) +
			legendItem('c-appt', esc(say('nv.sta.k_appt')));
		const perPeriod = card(
			'',
			heading(say(d.range.days <= 31 ? 'nv.sta.per_day' : 'nv.sta.per_week'), legend) +
				bars(columns, highest(columns.map((bar) => bar.top))),
		);
		const habits = card(
			'',
			heading(say('nv.sta.habits'), noteSpan('nv.sta.habits_sub')) +
				listOr(me.habits, habitRow, 'nv.sta.no_habits'),
		);
		const projects = card(
			'',
			heading(say('nv.sta.projects')) + listOr(me.projects, projectRow, 'nv.sta.no_projects'),
		);
		const moved = card(
			'',
			heading(say('nv.sta.moved')) +
				note('nv.sta.moved_sub') +
				listOr(me.delayed, movedRow, 'nv.sta.moved_none'),
		);
		const pair = (a, b) => `<div class="ts-grid2">${a}${b}</div>`;
		return (
			mineHero(d, me, best) +
			mineTiles(me) +
			pair(perPeriod, heatCard(me)) +
			pair(goldCard(me), habits) +
			pair(projects, moved)
		);
	}

	// ---- "Naota's tasks" -------------------------------------------------------------------------
	const KIND_KEYS = {
		reminder: 'nv.sta.k_reminder',
		loop: 'nv.sta.k_loop',
		kanban: 'nv.sta.k_kanban',
		notify: 'nv.sta.k_notify',
		watch: 'nv.sta.k_watch',
	};
	const KIND_COLOR = {
		reminder: '#8b5cf6',
		loop: '#38bdf8',
		kanban: '#f0c020',
		notify: '#ff9bd2',
		watch: '#34d36b',
	};
	const fact = (v, l) => `<div class="ts-fact"><b>${esc(v)}</b><span>${esc(l)}</span></div>`;
	const naotaShare = (week) =>
		week.me + week.ai ? Math.round((week.ai * 100) / (week.me + week.ai)) : 0;

	function aiHero(d, ai, me) {
		const total = ai.done + me.done;
		const lever = me.done ? formatNumber(ai.done / me.done, 1) : null;
		const [before, after] = say('nv.sta.ai_share', {
			p: periodLabel(storedRange()),
			pct: '\u0001',
		}).split('\u0001');
		const compared = d.ai.prev_done + d.me.prev_done;
		const previous = compared
			? `<span class="ts-chip ${ai.share >= ai.prev_share ? 'good' : ''}">${esc(say('nv.sta.share_prev', { n: ai.prev_share }))}</span>`
			: '';
		// Both sides keep room for their label however uneven the split; the night count has its own tile.
		const mine = me.done
			? `<div class="me" style="flex:${me.done} 1 0">${icon('circle-user')}<b>${esc(say('nv.sta.you_n', { n: me.done }))}</b></div>`
			: '';
		const naota = ai.done
			? `<div class="ai" style="flex:${ai.done} 1 0">${LOGO}<b>${esc(say('nv.sta.naota_n', { n: ai.done }))}</b></div>`
			: '';
		const empty = total ? '' : `<div class="none">${esc(say('nv.sta.nothing_yet'))}</div>`;
		const facts =
			fact(lever ? lever + 'x' : '-', say('nv.sta.lever')) +
			fact(formatNumber(total), say('nv.sta.total')) +
			fact(formatNumber(ai.handoffs), say('nv.sta.handoffs')) +
			fact(formatNumber(me.naota_ticks), say('nv.sta.ticks'));
		return card(
			'ts-hero ai',
			`<div class="ts-h"><h2>${esc(before)}<span class="ts-hl">${ai.share}%</span>${esc(after || '')}</h2>${previous}</div>` +
				`<div class="ts-split">${mine}${naota}${empty}</div>` +
				`<div class="ts-facts">${facts}</div>`,
		);
	}

	function aiTiles(ai) {
		const rel = ai.rel;
		const answered = rel.ok + rel.fail + rel.ask;
		const okPct = answered ? Math.round((rel.ok * 100) / answered) : null;
		const savedShift = ai.saved - ai.prev_saved;
		const savedSub = say('nv.sta.saved_sub', {
			n: (savedShift >= 0 ? '+' : '-') + fmtHours(Math.abs(savedShift)),
		});
		let doneSub = '';
		if (ai.prev_done != null) {
			const key = ai.done >= ai.prev_done ? 'nv.sta.more_prev' : 'nv.sta.less_prev';
			doneSub = say(key, { n: countThings(Math.abs(ai.done - ai.prev_done)) });
		}
		return (
			'<div class="ts-tiles">' +
			tile(say('nv.sta.saved'), fmtHours(ai.saved), savedSub, 'ai') +
			tile(say('nv.sta.ai_done'), countThings(formatNumber(ai.done)), doneSub, '') +
			tile(say('nv.sta.night'), countThings(formatNumber(ai.night)), say('nv.sta.night_sub'), '') +
			tile(
				say('nv.sta.ok'),
				okPct == null ? '-' : okPct + '%',
				rel.ask ? say('nv.sta.ask_n', { n: rel.ask }) : '',
				okPct != null && okPct >= 90 ? 'ok' : '',
			) +
			'</div>'
		);
	}

	// Eight weeks side by side: the owner and Naota.
	function weeksCard(d) {
		const top = highest(d.weeks.map((week) => Math.max(week.me, week.ai)));
		const height = (value) => Math.round((value * 150) / top);
		const columns = d.weeks.map((week, index) => ({
			label: index === 7 ? say('nv.sta.this_week') : 'T' + (index + 1),
			value: week.me + week.ai ? naotaShare(week) + '%' : '',
			tip: `${dmy(week.from)} - ${dmy(week.to)}: ${week.me} / ${week.ai}`,
			week,
		}));
		const pairs = columns
			.map(
				(col) =>
					`<div class="ts-bar" title="${esc(col.tip)}"><span class="ts-bv">${esc(col.value)}</span>` +
					`<div class="ts-pair"><i class="c-me" style="height:${height(col.week.me)}px"></i>` +
					`<i class="c-ai" style="height:${height(col.week.ai)}px"></i></div></div>`,
			)
			.join('');
		const labels = columns.map((col) => `<span>${esc(col.label)}</span>`).join('');
		const legend = legendItem('c-me', esc(say('nv.sta.you'))) + legendItem('c-ai', 'Naota');
		const trend = say('nv.sta.weeks_note', {
			a: naotaShare(d.weeks[0]),
			b: naotaShare(d.weeks[7]),
		});
		return card(
			'',
			heading(say('nv.sta.weeks_vs'), legend) +
				`<div class="ts-bars side">${pairs}</div><div class="ts-xl">${labels}</div>` +
				`<p class="ts-note">${esc(trend)}</p>`,
		);
	}

	function minutesForm(m) {
		const fields = Object.keys(KIND_KEYS)
			.map(
				(kind) =>
					`<label><span>${esc(say(KIND_KEYS[kind]))}</span>` +
					`<input type="number" min="0" max="600" inputmode="numeric" name="${kind}" value="${esc(m[kind])}">` +
					`<small>${esc(say('nv.sta.min_unit'))}</small></label>`,
			)
			.join('');
		return (
			`<form class="ts-mins" data-stmins="1">${fields}<div class="nv-acts end">` +
			`<button type="button" class="nv-btn ghost sm" data-act="st-mins">${esc(say('nv.cancel'))}</button>` +
			`<button type="submit" class="nv-btn pri sm">${esc(say('nv.save'))}</button></div></form>`
		);
	}

	// The time Naota handed back.
	function timeCard(d, ai) {
		const top = highest(d.weeks.map((week) => week.saved));
		const more = esc(say('info.more'));
		const info = `<button type="button" class="info-i" aria-expanded="false" aria-label="${more}" title="${more}">${icon('info')}</button>`;
		const workdays =
			ai.saved >= 240 ? say('nv.sta.workdays', { n: formatNumber(ai.saved / 480, 1) }) : '';
		const weekly = d.weeks
			.map((week, index) => {
				const height = Math.max(3, Math.round((week.saved * 70) / top));
				return (
					`<div class="ts-bar" title="${esc(dmy(week.from) + ': ' + fmtHours(week.saved))}"><div class="ts-stack">` +
					`<i class="${index === 7 ? 'c-ai' : 'c-ais'}" style="height:${height}px"></i></div></div>`
				);
			})
			.join('');
		const editor = editingMinutes
			? minutesForm(d.minutes)
			: `<button type="button" class="nv-btn sm ts-ai" data-act="st-mins">${esc(say('nv.sta.edit_minutes'))}</button>`;
		return card(
			'ts-time',
			heading(say('nv.sta.time_back'), info) +
				`<div class="info-body" hidden>${esc(say('nv.sta.time_how'))}</div>` +
				`<div class="ts-big ai"><b>${esc(fmtHours(ai.saved))}</b><span>${esc(workdays)}</span></div>` +
				`<div class="ts-bars thin">${weekly}</div>` +
				note('nv.sta.saved_weeks') +
				`<div class="ts-kv"><span>${esc(say('nv.sta.saved_total'))}</span><b>${esc(fmtHours(ai.saved_total || 0))}</b></div>` +
				editor,
		);
	}

	const RING = 'cx="21" cy="21" r="15.9" fill="none"';

	function kindsCard(ai) {
		const kinds = Object.keys(KIND_KEYS).filter((kind) => ai.by_kind[kind] && ai.by_kind[kind].n);
		const count = kinds.reduce((sum, kind) => sum + ai.by_kind[kind].n, 0);
		if (!count) return card('', heading(say('nv.sta.what')) + note('nv.sta.nothing_yet'));
		let offset = 25;
		let arcs = '';
		for (const kind of kinds) {
			const length = (ai.by_kind[kind].n * 100) / Math.max(1, count);
			arcs +=
				`<circle ${RING} stroke="${KIND_COLOR[kind]}" stroke-width="6" ` +
				`stroke-dasharray="${length.toFixed(2)} ${(100 - length).toFixed(2)}" stroke-dashoffset="${offset.toFixed(2)}"/>`;
			offset = (offset - length + 100) % 100;
		}
		const rows = kinds
			.map(
				(kind) =>
					`<div class="ts-kv"><span><i class="ts-dot" style="background:${KIND_COLOR[kind]}"></i>${esc(say(KIND_KEYS[kind]))}</span>` +
					`<b>${ai.by_kind[kind].n}</b><span class="ts-note">${esc(fmtHours(ai.by_kind[kind].minutes))}</span></div>`,
			)
			.join('');
		return card(
			'',
			heading(say('nv.sta.what')) +
				`<div class="ts-donut"><svg viewBox="0 0 42 42" role="img" aria-label="${esc(countThings(count))}">` +
				`<circle ${RING} stroke="currentColor" stroke-opacity=".08" stroke-width="6"/>${arcs}` +
				`<text x="21" y="23.5" text-anchor="middle">${count}</text></svg><div>${rows}</div></div>`,
		);
	}

	function agentRow(agent, ctx) {
		const core = agent.key === 'core';
		const tries = agent.ok + agent.fail;
		const success = tries ? Math.round((agent.ok * 100) / tries) + '%' : '-';
		return (
			`<div class="ts-agent">${core ? LOGO : ctx.avatar(agent.key, 30)}` +
			`<span class="ts-rt">${esc(core ? 'Naota Core' : agent.name || agent.key)}</span><b>${agent.n}</b>` +
			`<span class="ok">${success}</span><span class="ts-note">${esc(fmtHours(agent.minutes))}</span></div>`
		);
	}

	function dayCard(ai, me) {
		const top = highest([...ai.hours, ...me.hours]);
		const strip = (counts, cls) =>
			counts
				.map((count, hour) => {
					const opacity = count ? (0.25 + (0.75 * count) / top).toFixed(2) : 1;
					const empty = count ? '' : ';background:var(--ts-empty)';
					return `<i class="ts-hr ${cls}" style="opacity:${opacity}${empty}" title="${hour}h: ${count}"></i>`;
				})
				.join('');
		const ticks = ai.hours
			.map((_, hour) => `<small>${hour % 3 === 0 ? hour + 'h' : ''}</small>`)
			.join('');
		const night = ai.night
			? `<div class="ts-tip ai">${icon('moon')}${esc(say('nv.sta.night_tip', { n: ai.night }))}</div>`
			: '';
		return card(
			'',
			heading(say('nv.sta.day24')) +
				note('nv.sta.day24_sub') +
				`<div class="ts-24"><span class="me">${esc(say('nv.sta.you'))}</span>${strip(me.hours, 'c-me')}` +
				`<span class="ai">Naota</span>${strip(ai.hours, 'c-ai')}<span></span>${ticks}</div>` +
				night,
		);
	}

	// Bar classes, the count they show, and their label.
	const OUTCOMES = [
		['ok', 'ok', 'nv.sta.r_ok'],
		['re', 'retry', 'nv.sta.r_retry'],
		['ask', 'ask', 'nv.sta.r_ask'],
		['fail', 'fail', 'nv.sta.r_fail'],
	];

	function reliabilityCard(ai) {
		const rel = ai.rel;
		const total = Math.max(1, rel.ok + rel.retry + rel.ask + rel.fail);
		const widths = OUTCOMES.map(
			([cls, field]) => `<i class="${cls}" style="width:${(rel[field] * 100) / total}%"></i>`,
		);
		const keys = OUTCOMES.map(
			([cls, field, label]) =>
				`<span><i class="${cls}"></i>${esc(say(label))}<b>${rel[field]}</b></span>`,
		);
		const seconds = ai.avg_seconds;
		let average = '-';
		if (seconds) {
			average =
				seconds >= 60
					? say('nv.sta.minutes', { n: Math.round(seconds / 60) })
					: say('nv.sta.seconds', { n: seconds });
		}
		return card(
			'',
			heading(say('nv.sta.rel')) +
				`<div class="ts-relbar">${widths.join('')}</div><div class="ts-relk">${keys.join('')}</div>` +
				`<div class="ts-kv"><span>${esc(say('nv.sta.avg'))}</span><b>${esc(average)}</b></div>`,
		);
	}

	function ideaCard(idea) {
		const moved = idea.kind === 'moved';
		const kicker = moved
			? say('nv.sta.idea_moved', { n: idea.n })
			: say('nv.sta.idea_repeat', { n: idea.n });
		const how = moved ? say('nv.sta.idea_moved_how') : say('nv.sta.idea_repeat_how');
		const saving = say(moved ? 'nv.sta.idea_save_once' : 'nv.sta.idea_save_week', {
			t: fmtHours(idea.minutes),
		});
		return (
			`<div class="ts-idea"><span class="ts-kicker me">${esc(kicker)}</span><b>${esc(idea.title)}</b><p>${esc(how)}</p>` +
			`<div class="ts-ia"><span class="ok">${esc(saving)}</span>${giveButton(idea.id, 'pri ')}</div></div>`
		);
	}

	function aiHtml(d, ctx) {
		const ai = d.ai;
		const me = d.me;
		const agents = card(
			'',
			heading(say('nv.sta.agents'), noteSpan('nv.sta.agents_sub')) +
				listOr(ai.agents, (agent) => agentRow(agent, ctx), 'nv.sta.nothing_yet'),
		);
		let page =
			aiHero(d, ai, me) +
			aiTiles(ai) +
			`<div class="ts-grid2 wide">${weeksCard(d)}${timeCard(d, ai)}</div>` +
			`<div class="ts-grid2">${kindsCard(ai)}${agents}</div>` +
			`<div class="ts-grid2 wide">${dayCard(ai, me)}${reliabilityCard(ai)}</div>`;
		if (d.ideas && d.ideas.length) {
			page += card(
				'ts-ideas',
				heading(say('nv.sta.ideas'), noteSpan('nv.sta.ideas_sub')) +
					`<div class="ts-icards">${d.ideas.map(ideaCard).join('')}</div>`,
			);
		}
		return page;
	}

	// ---- The page section --------------------------------------------------------------------
	// ctx: {tab: "me"|"ai", brain, redraw(), avatar(slug, size)}
	function html(ctx) {
		const period = storedRange();
		const span = periodDates(period) || { from: '', to: '' };
		const shown = dmy(span.from) + (span.from !== span.to ? ' - ' + dmy(span.to) : '');
		const head =
			`<div class="ts-top"><span class="ts-dates">${esc(shown)}</span>` +
			`<button type="button" class="ts-range" data-act="st-range" aria-haspopup="dialog" aria-label="${esc(say('dr.title'))}">` +
			`${icon('calendar')}<span>${esc(periodLabel(period))}</span>${icon('chevron-down')}</button></div>`;
		const answer = answers[cacheKey(ctx)];
		load(ctx, false);
		if (!answer)
			return head + `<div class="nv-empty pg-loading">${esc(say('common.loading'))}</div>`;
		if (!answer.data || !answer.data.ok)
			return head + `<div class="nv-empty">${esc(say('nv.sta.error'))}</div>`;
		const mine = ctx.tab === 'me';
		const body = mine ? mineHtml(answer.data, ctx) : aiHtml(answer.data, ctx);
		return `<div class="ts ${mine ? 'me' : 'ai'}">${head}${body}</div>`;
	}

	function openRange(anchor, ctx) {
		const picker = pickerApi();
		if (!picker) return;
		picker.open(anchor, storedRange(), (chosen) => {
			try {
				window.localStorage.setItem(RANGE_KEY, JSON.stringify(chosen || { preset: 'd7' }));
			} catch (err) {
				// No storage in this browser: the choice lasts only until reload.
			}
			if (ctx.redraw) ctx.redraw();
		});
	}

	function toggleMinutes(ctx) {
		editingMinutes = !editingMinutes;
		if (ctx.redraw) ctx.redraw();
	}

	function saveMinutes(form, ctx) {
		const minutes = {};
		for (const input of form.querySelectorAll('input[name]'))
			minutes[input.name] = Number(input.value);
		const request = {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ brain: ctx.brain, minutes }),
		};
		return fetch('/tasks/stats/minutes', request).then(() => {
			editingMinutes = false;
			answers = {};
			if (ctx.redraw) ctx.redraw();
		});
	}

	function refresh() {
		answers = {};
	}

	const api = {
		html,
		openRange,
		toggleMinutes,
		saveMinutes,
		refresh,
		isEditing: () => editingMinutes,
		fmtHours,
		bestDay,
		goldWindow,
		deltaPct,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (hasWindow()) window.NaotaTaskStats = api;
})();
