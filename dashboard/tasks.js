// NAOTA Tasks page ("Nhiệm vụ"), described in nhiem-vu-spec. It took over from the separate Kanban and
// Recurring pages. The "Naota does" tab is built from what the server already stores (Kanban jobs,
// reminders, loops, page watches) and the "Run errors" list from incidents. Pure functions turn those
// sources into lists in the browser (`buildModel`, covered by node tests); `mountPage(node)` loads the
// data, draws, and hooks up the actions. Wide screens get a sticky side column (smart lists, assistants),
// the list beside it and a drawer for details. Phones drill down screen by screen (lists home, one list,
// one item) with only the tab row pinned.
(() => {
	'use strict';

	// Small helpers.
	function phrase(key, vars) {
		let str = typeof window !== 'undefined' && window.t ? window.t(key, vars) : key;
		if (vars)
			str = String(str).replace(/\{(\w+)\}/g, (match, prop) =>
				Object.prototype.hasOwnProperty.call(vars, prop) ? String(vars[prop]) : match,
			);
		return str;
	}
	function escapeHtml(todo) {
		return String(todo == null ? '' : todo).replace(
			/[&<>"']/g,
			(ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch],
		);
	}
	function iconSvg(name, className) {
		return typeof window !== 'undefined' && window.ic
			? window.ic(name, className ? { cls: className } : undefined)
			: '';
	}
	const twoDigits = (count) => String(count).padStart(2, '0');
	function isoDate(dayVal) {
		return `${dayVal.getFullYear()}-${twoDigits(dayVal.getMonth() + 1)}-${twoDigits(dayVal.getDate())}`;
	}
	function clockOf(dayVal) {
		return `${twoDigits(dayVal.getHours())}:${twoDigits(dayVal.getMinutes())}`;
	}
	function shiftDays(dayIso, count) {
		const dayVal = new Date(`${dayIso}T12:00:00`);
		dayVal.setDate(dayVal.getDate() + count);
		return isoDate(dayVal);
	}
	function uiLocale() {
		return (
			(typeof window !== 'undefined' &&
				window.NaotaI18n &&
				window.NaotaI18n.locale &&
				window.NaotaI18n.locale()) ||
			'vi-VN'
		);
	}

	// Model: pure functions that merge every source into items, recurring jobs and failures.
	const CORE_SLUG = 'naota-core'; // slug of Naota Core in GET /agents (SLUG in server/naota_core.py)
	const CLOSED = { done: 1, cancel: 1 };

	function cardAssistant(card) {
		const match = card && card.metadata,
			a = match && match.agent;
		if (a && a.slug) return a.slug;
		const prop = String((card && card.idempotency_key) || '');
		const mm = prop.match(/^agent:([^:]+):/);
		return mm ? mm[1] : CORE_SLUG;
	}
	// Who owns a job. A job made by a chatbot goes to that bot's assistant, or to the bot itself when its
	// assistant is not in this brain; sources.bots comes from GET /tasks/bots ({bots, jobs:
	// {"r:<id>"|"l:<slug>"|"k:<id>": bot id}}). A reminder or loop created in a partner chat carries that
	// assistant in `agent` and goes to it.
	function ownerResolver(sources) {
		const B = sources.bots || {},
			bots = {},
			known = {},
			jobs = B.jobs || {};
		for (const b of B.bots || []) {
			bots[b.id] = b;
		}
		for (const a of sources.agents || []) {
			known[a.slug] = 1;
		}
		return (key, createdBy, agent) => {
			if (agent && known[agent]) return agent;
			const cb = String(createdBy || ''),
				b = bots[jobs[key] || (cb.indexOf('bot:') === 0 ? cb.slice(4) : '')];
			if (!b) return CORE_SLUG;
			return b.agent && known[b.agent] ? b.agent : `bot:${b.id}`;
		};
	}
	function cardState(ch, now) {
		const str = ch.status;
		if (str === 'running') return 'run';
		if (str === 'review') return 'ask';
		if (str === 'blocked') {
			const prop = ch.block_kind || '';
			if (prop === 'needs_input' || prop === 'capability' || prop === 'acceptance_failed')
				return 'ask';
			if (prop === 'cancelled') return 'cancel';
			return 'calm';
		}
		if (str === 'done') return 'done';
		if (str === 'cancelled' || str === 'archived') return 'cancel';
		if (ch.not_before && ch.not_before > now) return 'sched';
		return 'queue';
	}
	function dateTimeOf(sec) {
		if (!sec) return { date: null, time: '' };
		const dayVal = new Date(sec * 1000);
		return { date: isoDate(dayVal), time: clockOf(dayVal) };
	}
	function intervalText(match) {
		match = Number(match || 0);
		if (!match) return '';
		if (match % 1440 === 0)
			return match === 1440
				? phrase('nv.rep.daily')
				: phrase('nv.rep.every_days', { n: match / 1440 });
		if (match % 60 === 0)
			return match === 60
				? phrase('nv.rep.hourly')
				: phrase('nv.rep.every_hours', { n: match / 60 });
		return phrase('nv.rep.every_min', { n: match });
	}
	function repeatText(rec) {
		if (rec.cron_human) return rec.cron_human;
		return intervalText(rec.repeat_min);
	}

	// Input: {kanban, viec, rems, watch, incidents, loopLog}. Output: {items, recurring, fails, log, ask, orch,
	// waiting}.
	function buildModel(sources, nowSec) {
		const now = nowSec || Math.floor(Date.now() / 1000);
		const todayIso = isoDate(new Date(now * 1000));
		const visibleItems = [],
			recurring = [],
			fails = [],
			log = [];
		const keyB = sources.kanban || {},
			ops = keyB.operations || {},
			whoOf = ownerResolver(sources);
		const seen = {};
		for (const prop of ['active', 'attention', 'queue', 'handled', 'history']) {
			for (const ch of ops[prop] || []) {
				if (!ch || seen[ch.id]) continue;
				seen[ch.id] = 1;
				let status = cardState(ch, now);
				// A finished job sits on its finishing day; an open job with a start time (not_before) sits on that time,
				// so a job still waiting past it counts as overdue.
				let when =
					status === 'done' || status === 'cancel'
						? ch.updated_at || ch.created_at
						: ch.not_before || 0;
				let ts = dateTimeOf(when);
				let md = ch.metadata || {};
				let entry = {
					id: `k:${ch.id}`,
					src: 'kanban',
					ref: ch.id,
					title: ch.title || ch.intent || '',
					desc: ch.intent || '',
					who:
						cardAssistant(ch) === CORE_SLUG
							? whoOf(`k:${ch.id}`, ch.created_by)
							: cardAssistant(ch),
					st: status,
					date: ts.date || (CLOSED[status] ? null : todayIso),
					time: ts.time,
					rep: '',
					result: ch.result || '',
					reason: ch.block_reason || '',
					blockKind: ch.block_kind || '',
					status: ch.status,
					needsApproval: !!ch.needs_approval,
					unverified:
						(ch.status === 'done' || ch.status === 'review') &&
						String(md.acceptance_check || '') === 'unverified',
					took: Number(md.run_seconds || 0),
					at: when || ch.created_at || 0,
					raw: ch,
				};
				visibleItems.push(entry);
				if (status === 'done' || status === 'cancel')
					log.push({
						at: entry.at,
						title: entry.title,
						text: entry.result,
						who: entry.who,
						ok: status === 'done',
						ref: entry.id,
					});
				if (status === 'calm' && (ch.block_kind === 'transient' || ch.block_kind === 'limit')) {
					fails.push({
						id: `kf:${ch.id}`,
						ref: entry.id,
						title: entry.title,
						at: ch.updated_at || now,
						why: ch.block_reason || '',
						open: true,
						self: true,
					});
				}
			}
		}
		const brains = (sources.viec && sources.viec.brains) || [];
		const brainPath = sources.brain || '';
		let ownerCall = brains.filter(
			(b) =>
				!brainPath ||
				b.path === brainPath ||
				b.name === brainPath ||
				(brainPath === 'brain' && b.is_default),
		);
		if (!ownerCall.length && brains.length) ownerCall = brains.filter((b) => b.is_default);
		for (const b of ownerCall) {
			(b.reminders || []).forEach((rec) => {
				const rep = repeatText(rec),
					paused = rec.status === 'paused',
					ts = dateTimeOf(rec.due_at);
				const title = rec.label || rec.text || '';
				const mode = rec.mode === 'notify' ? 'remind' : 'do',
					rwho = whoOf(`r:${rec.id}`, rec.created_by, rec.agent);
				if (rep) {
					// Show runs that were dropped because the previous run was late or slow, beside the schedule.
					const sc =
						rep +
						(Number(rec.missed_total) > 0
							? ` · ${phrase('nv.rep.missed', { n: Number(rec.missed_total) })}`
							: '');
					recurring.push({
						id: `r:${rec.id}`,
						src: 'reminder',
						ref: rec.id,
						title: title,
						who: rwho,
						sc: sc,
						next: rec.due_at || 0,
						on: !paused,
						running: !!rec.running,
						mode: mode,
						raw: rec,
					});
				}
				if (paused) return;
				visibleItems.push({
					id: `r:${rec.id}`,
					src: 'reminder',
					ref: rec.id,
					title: title,
					desc: rec.text || '',
					who: rwho,
					st: rec.running ? 'run' : 'sched',
					date: ts.date,
					time: ts.time,
					rep: rep,
					mode: mode,
					result: rec.result || '',
					reason: rec.error || '',
					at: rec.due_at || 0,
					raw: rec,
				});
			});
			(b.loops || []).forEach((loop) => {
				const paused = !!loop.auto_paused_reason,
					lwho = whoOf(`l:${loop.slug}`, '', loop.agent);
				recurring.push({
					id: `l:${loop.slug}`,
					src: 'loop',
					ref: loop.slug,
					title: loop.name || loop.slug,
					who: lwho,
					sc: intervalText(loop.interval_min),
					next: loop.next_run || 0,
					on: !!loop.enabled && !paused,
					running: !!loop.running,
					mode: 'do',
					raw: loop,
				});
				if (loop.enabled && loop.next_run && !paused) {
					const t2 = dateTimeOf(loop.next_run);
					visibleItems.push({
						id: `l:${loop.slug}`,
						src: 'loop',
						ref: loop.slug,
						title: loop.name || loop.slug,
						desc: '',
						who: lwho,
						st: loop.running ? 'run' : 'sched',
						date: t2.date,
						time: t2.time,
						rep: intervalText(loop.interval_min),
						mode: 'do',
						result: loop.last_summary || '',
						reason: '',
						at: loop.next_run,
						raw: loop,
					});
				}
				if (paused || Number(loop.fail_streak || 0) >= 2) {
					fails.push({
						id: `lf:${loop.slug}`,
						ref: `l:${loop.slug}`,
						title: loop.name || loop.slug,
						at: loop.last_run || now,
						why: loop.auto_paused_reason || loop.last_status || '',
						open: true,
						self: !paused,
					});
				}
			});
		}
		const hist = (sources.rems && sources.rems.history) || [];
		for (const rec of hist) {
			if (rec.status !== 'done' && rec.status !== 'failed') continue;
			let ts = dateTimeOf(rec.fired_at);
			let title = rec.label || rec.text || '',
				hwho = whoOf(`r:${rec.id}`, rec.created_by, rec.agent);
			if (rec.status === 'done') {
				visibleItems.push({
					id: `rh:${rec.id}`,
					src: 'reminder',
					ref: rec.id,
					title: title,
					desc: rec.text || '',
					who: hwho,
					st: 'done',
					date: ts.date,
					time: ts.time,
					rep: '',
					mode: rec.mode === 'notify' ? 'remind' : 'do',
					result: rec.result || '',
					reason: '',
					at: rec.fired_at || 0,
					raw: rec,
				});
			}
			log.push({
				at: rec.fired_at || 0,
				title: title,
				text: rec.result || rec.error || '',
				who: hwho,
				ok: rec.status === 'done',
				ref: `rh:${rec.id}`,
			});
			if (rec.status === 'failed')
				fails.push({
					id: `rf:${rec.id}`,
					ref: `rh:${rec.id}`,
					title: title,
					at: rec.fired_at || now,
					why: rec.error || '',
					open: false,
				});
		}
		for (const w of (sources.watch && sources.watch.watches) || []) {
			let on = w.status !== 'paused';
			recurring.push({
				id: `w:${w.id}`,
				src: 'watch',
				ref: w.id,
				title: w.title || w.url || '',
				who: CORE_SLUG,
				sc: intervalText(w.interval_min),
				next: w.next_at || 0,
				on: on,
				running: false,
				mode: 'do',
				raw: w,
			});
			if (Number(w.fail_streak || 0) > 0)
				fails.push({
					id: `wf:${w.id}`,
					ref: `w:${w.id}`,
					title: w.title || w.url || '',
					at: w.last_at || now,
					why: w.last_error || '',
					open: true,
					self: true,
				});
		}
		for (const incident of (sources.incidents && sources.incidents.incidents) || []) {
			if (
				brainPath &&
				incident.brain &&
				incident.brain !== brainPath &&
				!String(brainPath).endsWith(String(incident.brain))
			)
				continue;
			let open = incident.status !== 'resolved';
			fails.push({
				id: `i:${incident.id}`,
				ref: '',
				inc: incident.id,
				title: incident.title || incident.source || '',
				at: incident.last_at || incident.at || now,
				why: incident.message || incident.error || '',
				open: open,
				needYou: incident.status === 'needs_you',
			});
		}
		for (const evt of (sources.loopLog && sources.loopLog.entries) || []) {
			let match = String(evt).match(/^##\s*\[([^\]]+)\]\s*([^\n]*)\n?([\s\S]*)$/);
			if (match)
				log.push({
					at: 0,
					when: match[1],
					title: match[2],
					text: match[3].trim(),
					who: whoOf(`l:${match[2].split(' \u00b7 ')[0].trim()}`),
					ok: !/l\u1ed7i|error/i.test(match[2]),
					ref: '',
				});
		}
		// Overdue means it should have started before today and still has not.
		for (const entry of visibleItems) {
			entry.over = !CLOSED[entry.st] && entry.st !== 'run' && !!entry.date && entry.date < todayIso;
		}
		fails.sort((a, b) => b.at - a.at);
		log.sort((a, b) => (b.at || 0) - (a.at || 0));
		const ask = visibleItems.filter((one) => one.st === 'ask');
		const orch = keyB.orchestration || 'off';
		const waiting = visibleItems.filter((one) => one.src === 'kanban' && one.st === 'queue').length;
		return {
			items: visibleItems,
			recurring: recurring,
			fails: fails,
			log: log,
			ask: ask,
			orch: orch,
			waiting: waiting,
			today: todayIso,
			now: now,
		};
	}

	// Pure: does this item belong to the list with this id.
	function belongsToList(entry, list, todayIso) {
		if (list === 'all') return !CLOSED[entry.st];
		if (list === 'nodate') return !CLOSED[entry.st] && !entry.date;
		if (list.indexOf('proj:') === 0)
			return (
				(entry.tags || (entry.proj ? [entry.proj] : [])).indexOf(list.slice(5)) >= 0 &&
				!CLOSED[entry.st]
			);
		if (list === 'today') return entry.date === todayIso;
		if (list === 'week')
			return (
				!CLOSED[entry.st] &&
				!!entry.date &&
				entry.date > todayIso &&
				entry.date <= shiftDays(todayIso, 8)
			);
		if (list === 'over') return !!entry.over;
		if (list === 'done') return CLOSED[entry.st] && entry.st === 'done';
		if (list.indexOf('who:') === 0) return entry.who === list.slice(4) && !CLOSED[entry.st];
		return false;
	}
	function compareByTime(a, b) {
		const keyA = (a.date || '9999') + (a.time || '99'),
			keyB = (b.date || '9999') + (b.time || '99');
		return keyA < keyB ? -1 : keyA > keyB ? 1 : 0;
	}
	// Recurring jobs on the day timeline: soonest next run first, paused ones at the end.
	function compareTimeline(list) {
		return list.slice().sort((a, b) => {
			const keyA = (a.on ? 'a' : 'z') + String(a.next || 9e12).padStart(14, '0'),
				keyB = (b.on ? 'a' : 'z') + String(b.next || 9e12).padStart(14, '0');
			return keyA < keyB ? -1 : keyA > keyB ? 1 : 0;
		});
	}
	// Pure: turns the repeat picker into a server schedule. A cron expression when cron can express the rule,
	// otherwise a fixed interval (repeat_min) counted from a start time. rule = {unit:
	// min|hour|day|week|month|year, n, days}.
	function reminderSchedule(rule, date, time) {
		const hm = String(time || '08:00').split(':'),
			markup = Number(hm[0]) || 0,
			match = Number(hm[1]) || 0;
		const at = `${date || isoDate(new Date())}T${twoDigits(markup)}:${twoDigits(match)}`;
		if (!rule) return { at: at };
		const count = Math.max(1, rule.n || 1),
			dayVal = new Date(`${date || isoDate(new Date())}T12:00:00`);
		if (rule.unit === 'min') return { repeat_min: count, at: at };
		if (rule.unit === 'hour') return { repeat_min: count * 60, at: at };
		if (rule.unit === 'day')
			return count === 1
				? { cron: `${match} ${markup} * * *` }
				: { repeat_min: count * 1440, at: at };
		if (rule.unit === 'week') {
			const days = rule.days && rule.days.length ? rule.days.slice().sort() : [dayVal.getDay()];
			return count === 1
				? { cron: `${match} ${markup} * * ${days.join(',')}` }
				: { repeat_min: count * 7 * 1440, at: at };
		}
		if (rule.unit === 'month')
			return {
				cron: `${match} ${markup} ${dayVal.getDate()} ${count === 1 ? '*' : `*/${count}`} *`,
			};
		if (rule.unit === 'year')
			return { cron: `${match} ${markup} ${dayVal.getDate()} ${dayVal.getMonth() + 1} *` };
		return { at: at };
	}
	// Pure: cron expression for the simple repeat choice in the add form.
	function cronOfRule(rep, date, time) {
		const hm = String(time || '08:00').split(':'),
			markup = Number(hm[0]) || 0,
			match = Number(hm[1]) || 0;
		const dayVal = date ? new Date(`${date}T12:00:00`) : new Date();
		if (rep === 'daily') return `${match} ${markup} * * *`;
		if (rep === 'weekdays') return `${match} ${markup} * * 1-5`;
		if (rep === 'weekly') return `${match} ${markup} * * ${dayVal.getDay()}`;
		if (rep === 'monthly') return `${match} ${markup} ${dayVal.getDate()} * *`;
		return '';
	}

	// The owner's own tasks ("Mine" tab).
	function dayIndex(dayIso) {
		return Math.round(new Date(`${dayIso}T12:00:00Z`).getTime() / 86400000);
	}
	function weekdayOf(dayIso) {
		return new Date(`${dayIso}T12:00:00Z`).getUTCDay();
	}
	// Pure: does the repeat rule {unit, n, days}, counted from `start`, land on the given day.
	function fallsOn(rep, start, dayIso) {
		if (!rep || !start || dayIso < start) return false;
		const count = Math.max(1, rep.n || 1),
			d0 = dayIndex(start),
			dayVal = dayIndex(dayIso);
		if (rep.unit === 'day') return (dayVal - d0) % count === 0;
		if (rep.unit === 'week') {
			const days = rep.days && rep.days.length ? rep.days : [weekdayOf(start)];
			if (days.indexOf(weekdayOf(dayIso)) < 0) return false;
			const w0 = Math.floor((d0 + 3) / 7),
				w = Math.floor((dayVal + 3) / 7); // Monday is the first day of a week
			return (w - w0) % count === 0;
		}
		const str = start.split('-').map(Number),
			x = dayIso.split('-').map(Number);
		// A month without that day (the 31st, 29 February) uses its last day instead.
		const last = new Date(Date.UTC(x[0], x[1], 0)).getUTCDate(),
			dayOk = str[2] === x[2] || (str[2] > last && x[2] === last);
		if (rep.unit === 'month')
			return dayOk && ((x[0] - str[0]) * 12 + (x[1] - str[1])) % count === 0;
		if (rep.unit === 'year') return str[1] === x[1] && dayOk && (x[0] - str[0]) % count === 0;
		return false;
	}
	function nextOccurrence(rep, start, from) {
		for (
			let one = 0, dayVal = from < start ? start : from;
			one < 800;
			one++, dayVal = shiftDays(dayVal, 1)
		)
			if (fallsOn(rep, start, dayVal)) return dayVal;
		return null;
	}
	// Pure: the last occurrence before today, or null.
	function previousOccurrence(rep, start, todayIso) {
		for (
			let one = 0, dayVal = shiftDays(todayIso, -1);
			one < 800 && dayVal >= start;
			one++, dayVal = shiftDays(dayVal, -1)
		)
			if (fallsOn(rep, start, dayVal)) return dayVal;
		return null;
	}
	// Kept as plain string keys because the i18n test reads them from this file: weekday short names (index 0
	// is Sunday) and the repeat units.
	const WEEKDAY_KEYS = [
		'nv.wd.sun',
		'nv.wd.mon',
		'nv.wd.tue',
		'nv.wd.wed',
		'nv.wd.thu',
		'nv.wd.fri',
		'nv.wd.sat',
	];
	const REPEAT_KEYS = {
		min: 'nv.rp.u_min',
		hour: 'nv.rp.u_hour',
		day: 'nv.rp.u_day',
		week: 'nv.rp.u_week',
		month: 'nv.rp.u_month',
		year: 'nv.rp.u_year',
	};
	function describeRepeat(rep, time) {
		if (!rep) return '';
		let count = rep.n || 1,
			at = time ? ` ${phrase('nv.rep.at', { t: time })}` : '',
			str;
		if (rep.unit === 'day')
			str = count === 1 ? phrase('nv.rep.daily') : phrase('nv.rep.every_days', { n: count });
		else if (rep.unit === 'week') {
			const names = (rep.days || [])
				.slice()
				.sort((a, b) => ((a + 6) % 7) - ((b + 6) % 7))
				.map((dayVal) => phrase(WEEKDAY_KEYS[dayVal]));
			str =
				(count === 1 ? phrase('nv.rep.weekly') : phrase('nv.rep.every_weeks', { n: count })) +
				(names.length ? ` (${names.join(', ')})` : '');
		} else if (rep.unit === 'month')
			str = count === 1 ? phrase('nv.rep.monthly') : phrase('nv.rep.every_months', { n: count });
		else str = count === 1 ? phrase('nv.rep.yearly') : phrase('nv.rep.every_years', { n: count });
		return str + at;
	}
	// Pure builders for the "Mine" tab, fed by GET /my-tasks. A repeating task shows its next occurrence from
	// today, plus the most recent missed one (overdue, can be ticked) when it was not done. An appointment on
	// `date` running from `time` to `end` is "past" after it ends, "live" while it runs and "todo" before.
	function appointmentPhase(date, time, end, todayIso, nowHM) {
		if (!date || date < todayIso) return date ? 'past' : 'todo';
		if (date > todayIso) return 'todo';
		if (end && nowHM >= end) return 'past';
		if (time && nowHM >= time) return 'live';
		return 'todo';
	}
	// Pure helpers for one task: its tags (several are allowed; older stores keep a single `project`), its
	// subtasks in display order (open first, ticked ones at the bottom, each keeping its stored index), and the
	// links found in its notes ([[note]] into the brain and plain https:// links).
	function tagList(todo) {
		if (todo && Array.isArray(todo.tags))
			return todo.tags.filter((x, one, a) => x && a.indexOf(x) === one);
		return todo && todo.project ? [todo.project] : [];
	}
	function subtaskOrder(subs) {
		const bucket = (subs || []).map((x, one) => one);
		return bucket.filter((one) => !subs[one].done).concat(bucket.filter((one) => subs[one].done));
	}
	function linksInText(text) {
		let out = [],
			seen = {},
			str = String(text || ''),
			match;
		const WL = /\[\[([^\]|#\n]+)(?:#[^\]|\n]*)?(?:\|([^\]\n]+))?\]\]/g,
			URL = /https?:\/\/[^\s<>"'\])]+/g;
		while ((match = WL.exec(str))) {
			const tg = match[1].trim();
			if (!tg || seen[`w:${tg}`]) continue;
			seen[`w:${tg}`] = 1;
			out.push({
				wiki: true,
				target: tg,
				label: (match[2] || '').trim() || tg.split('/').pop().replace(/\.md$/i, ''),
			});
		}
		while ((match = URL.exec(str))) {
			const u = match[0].replace(/[.,;:!?]+$/, '');
			if (seen[`u:${u}`]) continue;
			seen[`u:${u}`] = 1;
			out.push({ wiki: false, url: u, label: u.replace(/^https?:\/\/(www\.)?/, '').slice(0, 40) });
		}
		return out;
	}
	function buildOwnerModel(store, todayIso, nowHM) {
		const visibleItems = [],
			recurring = [],
			hm = nowHM || '00:00';
		const start = (todo) =>
			todo.date || (todo.created_at ? isoDate(new Date(todo.created_at * 1000)) : todayIso);
		((store && store.tasks) || []).forEach((todo) => {
			const base = {
				src: 'mine',
				ref: todo.id,
				title: todo.title,
				desc: todo.notes || '',
				who: 'me',
				proj: tagList(todo)[0] || '',
				tags: tagList(todo),
				time: todo.time || '',
				kind: todo.kind || 'task',
				fromNaota: !!todo.from_naota,
				raw: todo,
				end: todo.end || '',
			};
			if (todo.kind === 'appt') {
				// Nobody ticks an appointment; it becomes "past" by itself once its time is over. A time the owner chose to
				// skip is hidden and the following one shows.
				const skA = todo.skip_dates || {},
					nextA = (from) => {
						let dayVal = nextOccurrence(todo.repeat, start(todo), from);
						for (let grp = 0; dayVal && skA[dayVal] && grp < 50; grp++)
							dayVal = nextOccurrence(todo.repeat, start(todo), shiftDays(dayVal, 1));
						return dayVal;
					};
				const first = todo.repeat ? nextA(todayIso) : todo.date;
				const occs = [first];
				if (
					todo.repeat &&
					first === todayIso &&
					appointmentPhase(todayIso, todo.time, todo.end, todayIso, hm) === 'past'
				)
					occs.push(nextA(shiftDays(todayIso, 1)));
				occs.forEach((dayVal, one) => {
					if (!dayVal) return;
					const as = appointmentPhase(dayVal, todo.time, todo.end, todayIso, hm);
					visibleItems.push(
						Object.assign({}, base, {
							id:
								one || !todo.repeat
									? one
										? `mn:${todo.id}:${dayVal}`
										: `m:${todo.id}`
									: dayVal === todayIso
										? `m:${todo.id}`
										: `mn:${todo.id}:${dayVal}`,
							date: dayVal,
							st: as === 'past' ? 'done' : 'todo',
							live: as === 'live',
							appt: true,
							rep: todo.repeat ? describeRepeat(todo.repeat) : '',
							occ: dayVal,
							over: false,
						}),
					);
				});
				if (todo.repeat)
					recurring.push(
						Object.assign({}, base, {
							id: `m:${todo.id}`,
							sc: describeRepeat(todo.repeat, todo.time),
							nextDate: first,
							on: true,
							appt: true,
							habit: false,
						}),
					);
				return;
			}
			if (!todo.repeat) {
				const done = todo.status === 'done';
				visibleItems.push(
					Object.assign({}, base, {
						id: `m:${todo.id}`,
						date: todo.date || null,
						st: done ? 'done' : todo.status === 'cancelled' ? 'cancel' : 'todo',
						doneAt: todo.done_at || 0,
						over: !done && !!todo.date && todo.date < todayIso && todo.kind !== 'appt',
					}),
				);
				return;
			}
			const st0 = start(todo),
				dd = todo.done_dates || {};
			let next = nextOccurrence(todo.repeat, st0, todayIso),
				skd = todo.skip_dates || {};
			for (let sg = 0; next && skd[next] && !dd[next] && sg < 50; sg++)
				next = nextOccurrence(todo.repeat, st0, shiftDays(next, 1));
			recurring.push(
				Object.assign({}, base, {
					id: `m:${todo.id}`,
					sc: describeRepeat(todo.repeat, todo.time),
					nextDate: next,
					on: true,
					habit: !!(todo.habit && !todo.habit.off),
					doneToday: !!dd[todayIso],
					sched: fallsOn(todo.repeat, st0, todayIso),
				}),
			);
			// The occurrence for today keeps the task id, so ticking that row ticks today; a later occurrence gets an
			// id that includes its date.
			if (next)
				visibleItems.push(
					Object.assign({}, base, {
						id: next === todayIso ? `m:${todo.id}` : `mn:${todo.id}:${next}`,
						date: next,
						st: next === todayIso && dd[todayIso] ? 'done' : 'todo',
						rep: describeRepeat(todo.repeat),
						occ: next,
						over: false,
					}),
				);
			const miss = previousOccurrence(todo.repeat, st0, todayIso);
			if (miss && !dd[miss] && !(todo.skip_dates || {})[miss] && todo.kind !== 'appt')
				visibleItems.push(
					Object.assign({}, base, {
						id: `mo:${todo.id}:${miss}`,
						date: miss,
						st: 'todo',
						rep: describeRepeat(todo.repeat),
						occ: miss,
						over: true,
					}),
				);
			for (const dayVal of Object.keys(dd)) {
				if (dayVal !== todayIso)
					visibleItems.push(
						Object.assign({}, base, {
							id: `md:${todo.id}:${dayVal}`,
							date: dayVal,
							st: 'done',
							rep: describeRepeat(todo.repeat),
							occ: dayVal,
							doneAt: dd[dayVal].at || 0,
							over: false,
						}),
					);
			}
		});
		// Events from a connected Google Calendar (read only) are listed beside the appointments.
		for (const evt of (store && store.gcal) || []) {
			let ch = calendarWhen(evt);
			if (!ch.date) continue;
			let as = appointmentPhase(ch.date, ch.time, ch.end, todayIso, hm);
			visibleItems.push({
				id: `g:${evt.id}`,
				src: 'gcal',
				ref: evt.id,
				title: evt.title,
				desc: '',
				who: 'me',
				proj: '',
				time: ch.time,
				end: ch.end,
				kind: 'appt',
				raw: {
					location: evt.location || '',
					link: evt.link || '',
					source: evt.source || '',
					all_day: !!evt.all_day,
				},
				appt: true,
				gcal: true,
				date: ch.date,
				st: as === 'past' ? 'done' : 'todo',
				live: as === 'live',
				rep: '',
				occ: ch.date,
				over: false,
			});
		}
		return { items: visibleItems, recurring: recurring };
	}
	// Local date and times of a calendar event. All-day events have no time; timed ones are converted to the
	// browser's time zone.
	function calendarWhen(evt) {
		if (evt.all_day || /^\d{4}-\d{2}-\d{2}$/.test(evt.start || ''))
			return { date: String(evt.start || '').slice(0, 10), time: '', end: '' };
		const a = new Date(evt.start),
			b = evt.end ? new Date(evt.end) : null;
		if (isNaN(a)) return { date: '', time: '', end: '' };
		const endHm = b && !isNaN(b) ? (isoDate(b) === isoDate(a) ? clockOf(b) : '23:59') : '';
		return { date: isoDate(a), time: clockOf(a), end: endHm };
	}

	// Habits. A habit is one of the owner's repeating tasks with `habit` set. Only days the repeat lands on
	// count; other days are rest days and neither freeze, break nor count. Missing one session freezes the
	// streak, missing the next one too ends it, and doing the following session melts the freeze. A once-a-week
	// habit is counted in weeks, a monthly one in months.
	function isHabit(todo) {
		return !!(todo && todo.repeat && todo.habit && !todo.habit.off);
	}
	function habitDay(todo, todayIso) {
		if (!todo || !todo.repeat || !todo.habit) return null;
		const anchor = todo.date || todo.habit.start || todayIso,
			from = todo.habit.start && todo.habit.start > anchor ? todo.habit.start : anchor;
		let dd = todo.done_dates || {},
			days = {},
			current = 0,
			best = 0,
			miss = 0,
			prev = null;
		for (
			let one = 0, dayVal = from;
			one < 1500 && dayVal <= todayIso;
			one++, dayVal = shiftDays(dayVal, 1)
		) {
			if (!fallsOn(todo.repeat, anchor, dayVal)) {
				days[dayVal] = 'r';
				continue;
			}
			if (dayVal === todayIso && !dd[dayVal]) {
				days[dayVal] = 'todo';
				break;
			}
			if (dd[dayVal]) {
				current++;
				miss = 0;
				days[dayVal] = 'f';
			} else if (++miss === 1) days[dayVal] = 'i';
			else {
				days[dayVal] = 'x';
				if (prev && days[prev] === 'i') days[prev] = 'x';
				current = 0;
			}
			if (current > best) best = current;
			prev = dayVal;
		}
		const rest = days[todayIso] === 'r',
			last = prev && prev !== todayIso ? prev : null;
		return {
			cur: current,
			best: best,
			days: days,
			rest: rest,
			last: last,
			next: nextOccurrence(todo.repeat, anchor, shiftDays(todayIso, 1)),
			anchor: anchor,
			frozen: !!(last && days[last] === 'i' && (days[todayIso] === 'todo' || rest)),
			doneToday: days[todayIso] === 'f',
			by: dd,
		};
	}
	// The time of day the owner usually ticks it (median of the last 30 ticks), or "" with fewer than 3 ticks.
	function habitualTime(todo) {
		const ats = Object.keys(todo.done_dates || {})
			.sort()
			.slice(-30)
			.map((prop) => Number((todo.done_dates[prop] || {}).at || 0))
			.filter((x) => x > 0)
			.map((x) => {
				const dayVal = new Date(x * 1000);
				return dayVal.getHours() * 60 + dayVal.getMinutes();
			})
			.sort((a, b) => a - b);
		if (ats.length < 3) return '';
		const match = ats[Math.floor(ats.length / 2)];
		return `${twoDigits(Math.floor(match / 60))}:${twoDigits(match % 60)}`;
	}
	const STREAK_MILESTONES = [7, 14, 30, 50, 100, 200, 365, 500, 1000];
	// Pure: header of the Habits list (today done/due, frozen count, best streak, this week's rate) and the
	// lines the mascot says.
	function habitSummary(tasks, todayIso) {
		const H = (tasks || []).filter(isHabit),
			wd = (new Date(`${todayIso}T12:00:00`).getDay() + 6) % 7,
			mon = shiftDays(todayIso, -wd);
		let due = 0,
			done = 0,
			ice = 0,
			wkDone = 0,
			wkAll = 0,
			top = null,
			rest = [];
		H.forEach((todo) => {
			const prop = habitDay(todo, todayIso);
			if (prop.rest && !prop.frozen) rest.push(todo);
			if (!prop.rest) due++;
			if (prop.doneToday) done++;
			if (prop.frozen) ice++;
			if (!top || prop.cur > top.k.cur) top = { t: todo, k: prop };
			for (let dayVal = mon; dayVal <= todayIso; dayVal = shiftDays(dayVal, 1)) {
				const status = prop.days[dayVal];
				if (!status || status === 'todo' || status === 'r') continue;
				wkAll++;
				if (status === 'f') wkDone++;
			}
		});
		return {
			H: H,
			due: due,
			done: done,
			ice: ice,
			top: top,
			rest: rest,
			wk: wkAll ? Math.round((wkDone * 100) / wkAll) : 0,
		};
	}
	// Mascot lines. Lines Core wrote for today (the `coach` field of GET /my-tasks) beat the built-in ones;
	// their {placeholders} are filled here with live numbers, so a line stays correct as the owner ticks things
	// off during the day.
	function lineFill(str, v) {
		return String(str).replace(/\{(\w+)\}/g, (match, prop) =>
			v[prop] != null ? String(v[prop]) : match,
		);
	}
	function habitReport(status, todayIso, coach) {
		const activeModel = [],
			short = (str) =>
				String(str)
					.replace(/\s+\d+\s*\S+$/, '')
					.toLowerCase();
		const C = coach && coach.date === todayIso ? coach : null,
			H = (C && C.head) || {},
			CH = (C && C.habits) || {};
		const say = (key, prop, v) => (H[key] ? lineFill(H[key], v) : phrase(prop, v));
		for (const todo of status.H) {
			let prop = habitDay(todo, todayIso);
			if (!prop.frozen) continue;
			let v = {
				name: short(todo.title),
				last: dayCountWord(prop.last, todayIso),
				next: prop.rest ? dayCountWord(prop.next, todayIso) : phrase('nv.d.today_low'),
				n: prop.cur,
			};
			activeModel.push({
				mood: 'suspicious',
				tx:
					CH[todo.id] && CH[todo.id].frozen
						? lineFill(CH[todo.id].frozen, v)
						: phrase('nv.h.say.frozen', v),
			});
		}
		if (status.due && status.done === status.due)
			activeModel.push({ mood: 'love', tx: say('all', 'nv.h.say.all', { n: status.due }) });
		else if (status.done)
			activeModel.push({
				mood: 'excited',
				tx: say('part', 'nv.h.say.part', {
					done: status.done,
					due: status.due,
					left: status.due - status.done,
				}),
			});
		if (status.top && status.top.k.cur) {
			const nextItem = STREAK_MILESTONES.find((match) => match > status.top.k.cur);
			if (nextItem)
				activeModel.push({
					mood: nextItem - status.top.k.cur <= 3 ? 'gang' : 'wink',
					tx: say('mile', 'nv.h.say.mile', {
						left: nextItem - status.top.k.cur,
						name: short(status.top.t.title),
						n: nextItem,
					}),
				});
		}
		if (status.rest.length)
			activeModel.push({
				mood: 'sleepy',
				tx: say('rest', 'nv.h.say.rest', {
					names: status.rest.map((todo) => short(todo.title)).join(', '),
				}),
			});
		if (status.wk >= 80)
			activeModel.push({ mood: 'happy', tx: say('week', 'nv.h.say.week', { n: status.wk }) });
		if (!activeModel.length)
			activeModel.push({ mood: 'curious', tx: say('start', 'nv.h.say.start', {}) });
		return activeModel;
	}
	function dayCountWord(dayIso, todayIso) {
		if (!dayIso) return '';
		if (dayIso === todayIso) return phrase('nv.d.today_low');
		if (dayIso === shiftDays(todayIso, -1)) return phrase('nv.d.yday_low');
		if (dayIso === shiftDays(todayIso, 1)) return phrase('nv.d.tom_low');
		return [
			`${phrase(WEEKDAY_KEYS[new Date(`${dayIso}T12:00:00`).getDay()])} `,
			`${Number(dayIso.slice(8))}/${Number(dayIso.slice(5, 7))}`,
		].join('');
	}

	// "Nhịp hôm nay" (today's rhythm), pure: clean days, priorities and the strip above the owner's lists. The
	// aim is that no task is left lying around. A day is CLEAN when every task due on it was dealt with (done,
	// moved or deleted), nothing overdue remains and at least one thing was finished. An unclean day freezes
	// the chain, clearing its leftovers the next day melts it, and two unclean days in a row break it; an empty
	// day changes nothing. `store.clean.days` ({iso: "c" | "i" | "e" | "x"}) holds the server's verdict up to
	// yesterday, and today is judged here live. The owner asked for a single star per day because choosing
	// among three was too much, so starring another task of the same day moves the star rather than refusing.
	const STARS_PER_DAY = 1,
		TASK_MILESTONES = [10, 25, 50, 100, 200, 500, 1000];
	function isPlainTask(one) {
		return !!one && one.src === 'mine' && !one.appt && !(one.raw && isHabit(one.raw));
	}
	// Stars belong to the day of their task (the owner stars tomorrow's work in advance), so every day has its
	// own STARS_PER_DAY slots: tomorrow's star never uses up today's, and starring a task for tomorrow leaves
	// it on tomorrow.
	function starredOn(me, day) {
		return ((me && me.items) || []).filter(
			(one) =>
				one.src === 'mine' &&
				!one.appt &&
				one.date === day &&
				one.id.indexOf('md:') !== 0 &&
				one.raw &&
				one.raw.star,
		);
	}
	function dayPulse(me, store, todayIso) {
		const I = ((me && me.items) || []).filter(isPlainTask);
		const over = I.filter((one) => one.over && !CLOSED[one.st]);
		const todays = I.filter((one) => one.date === todayIso && one.id.indexOf('md:') !== 0);
		const tdOpen = todays.filter((one) => !CLOSED[one.st]);
		const star = starredOn(me, todayIso);
		const doneToday = I.filter(
			(one) =>
				one.st === 'done' &&
				(one.date === todayIso ||
					(one.doneAt && isoDate(new Date(one.doneAt * 1000)) === todayIso)),
		).length;
		const clean = !over.length && !tdOpen.length && doneToday > 0;
		let days = (store && store.clean && store.clean.days) || {},
			run = 0,
			best = 0;
		for (const prop of Object.keys(days)
			.filter((prop) => prop < todayIso)
			.sort()) {
			if (days[prop] === 'x') run = 0;
			else if (days[prop] === 'c') {
				run++;
				if (run > best) best = run;
			}
		}
		const current = run + (clean ? 1 : 0);
		let H = ((store && store.tasks) || []).filter(isHabit),
			hDue = 0,
			hDone = 0;
		for (const todo of H) {
			let prop = habitDay(todo, todayIso);
			if (!prop.rest) hDue++;
			if (prop.doneToday) hDone++;
		}
		return {
			over: over,
			today: todays,
			todayOpen: tdOpen,
			todayDone: todays.length - tdOpen.length,
			star: star,
			starDone: star.filter((one) => CLOSED[one.st]).length,
			doneToday: doneToday,
			clean: clean,
			left: over.length + tdOpen.length,
			frozen: days[shiftDays(todayIso, -1)] === 'i' && over.length > 0 && !clean,
			cur: current,
			best: Math.max(best, current),
			days: days,
			hN: H.length,
			hDue: hDue,
			hDone: hDone,
		};
	}

	const pureApi = {
		pulseCalc: dayPulse,
		starsOn: starredOn,
		isTaskItem: isPlainTask,
		apptState: appointmentPhase,
		habitCalc: habitDay,
		habitStats: habitSummary,
		habitLines: habitReport,
		usualTime: habitualTime,
		model: buildModel,
		mineModel: buildOwnerModel,
		occursOn: fallsOn,
		nextOcc: nextOccurrence,
		prevOcc: previousOccurrence,
		repHuman: describeRepeat,
		inList: belongsToList,
		tagsOf: tagList,
		subOrder: subtaskOrder,
		linksIn: linksInText,
		byTime: compareByTime,
		byTimeline: compareTimeline,
		cronFor: cronOfRule,
		naotaSchedule: reminderSchedule,
		kanbanState: cardState,
		addDays: shiftDays,
	};
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = pureApi;
		return;
	}

	// Page.
	const NAOTA_LISTS = [
		['all', 'list', 'nv.l.all', 'c-all'],
		['today', 'sun', 'nv.l.today', 'c-today'],
		['week', 'calendar', 'nv.l.week', 'c-week'],
		['over', 'clock-alert', 'nv.l.over', 'c-over'],
		['rep', 'repeat', 'nv.l.rep', 'c-rep'],
		['err', 'triangle-alert', 'nv.l.err', 'c-err'],
		['done', 'circle-check', 'nv.l.done', 'c-done'],
		['log', 'scroll-text', 'nv.l.log', 'c-log'],
	];
	const OWNER_LISTS = [
		['all', 'list', 'nv.l.all', 'c-all'],
		['today', 'sun', 'nv.l.today', 'c-today'],
		['week', 'calendar', 'nv.l.week', 'c-week'],
		['over', 'clock-alert', 'nv.l.over', 'c-over'],
		['nodate', 'inbox', 'nv.l.nodate', 'c-nodate'],
		['rep', 'repeat', 'nv.l.rep', 'c-rep'],
		['habit', 'flame', 'nv.l.habit', 'c-habit'],
		['done', 'circle-check', 'nv.l.done', 'c-done'],
	];
	const PALETTE = [
		'#ef4444',
		'#f97316',
		'#eab308',
		'#22c55e',
		'#14b8a6',
		'#3b82f6',
		'#8b5cf6',
		'#ec4899',
		'#64748b',
	];
	const LIST_STEP = 6;
	const STORAGE_PREFIX = 'naota.nv.';
	function readStored(prop, dayVal) {
		try {
			const v = localStorage.getItem(STORAGE_PREFIX + prop);
			return v == null ? dayVal : v;
		} catch (evt) {
			return dayVal;
		}
	}
	function writeStored(prop, v) {
		try {
			localStorage.setItem(STORAGE_PREFIX + prop, v);
		} catch (evt) {
			/* private browsing */
		}
	}

	let state = null; // state of the one page mounted right now

	function activeBrain() {
		return typeof window !== 'undefined' && window.currentBrainPath
			? window.currentBrainPath()
			: 'brain';
	}
	async function fetchJson(url) {
		try {
			const rec = await fetch(url, { cache: 'no-store' });
			return rec.ok ? await rec.json() : null;
		} catch (evt) {
			return null;
		}
	}
	// Old servers (404) and crashes (500) answer {"detail": ...} without an "ok" field; treat that as a
	// failure, not a success.
	async function toResult(rec) {
		let j = await rec.json().catch(() => ({}));
		if (!rec.ok && (!j || j.ok === undefined))
			j = {
				ok: false,
				error: (j && typeof j.detail === 'string' && j.detail) || `HTTP ${rec.status}`,
			};
		return j;
	}
	async function sendForm(url, fields) {
		const fd = new FormData();
		for (const prop of Object.keys(fields || {})) {
			if (fields[prop] != null) fd.append(prop, fields[prop]);
		}
		try {
			return toResult(await fetch(url, { method: 'POST', body: fd }));
		} catch (evt) {
			return { ok: false, error: String(evt) };
		}
	}
	async function sendJson(url, body) {
		try {
			return toResult(
				await fetch(url, {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify(body),
				}),
			);
		} catch (evt) {
			return { ok: false, error: String(evt) };
		}
	}
	function ownerCall(body) {
		return sendJson(
			body.__url,
			Object.assign({ brain: activeBrain() }, body, { __url: undefined }),
		);
	}

	// Snapshot of the page as last shown, kept after it closes so the next visit draws it straight away and
	// refreshes in the background. Without it every visit showed a blank "Loading" until all nine requests were
	// back. Used only for the same brain and while fresh.
	let lastView = null;
	const LAST_VIEW_TTL_MS = 10 * 60 * 1000;
	function rememberView() {
		if (!state || !state.ai) return;
		lastView = {
			brain: activeBrain(),
			at: Date.now(),
			day: isoDate(new Date()),
			agents: state.agents,
			bots: state.bots,
			brains: state.brains,
			notify: state.notify,
			ai: state.ai,
			my: state.my,
			me: state.me,
			gcal: state.gcal,
			calAt: state.calAt,
		};
	}
	function restoreView() {
		if (
			!lastView ||
			lastView.brain !== activeBrain() ||
			Date.now() - lastView.at > LAST_VIEW_TTL_MS ||
			lastView.day !== isoDate(new Date())
		)
			return false;
		for (const prop of ['agents', 'bots', 'brains', 'notify', 'ai', 'my', 'me', 'gcal', 'calAt']) {
			state[prop] = lastView[prop];
		}
		hideFolded();
		state.loaded = true;
		return true;
	}

	async function refreshData() {
		const b = activeBrain(),
			enc = encodeURIComponent(b);
		const asked = state; // the page that sent these requests
		const res = await Promise.all([
			fetchJson(`/kanban?brain=${enc}&history=40`),
			fetchJson('/viec/all'),
			fetchJson(`/reminders?brain=${enc}`),
			fetchJson(`/watch?brain=${enc}`),
			fetchJson('/incidents?limit=50'),
			fetchJson(`/loops/log?brain=${enc}&limit=60`),
			state.agents ? Promise.resolve(null) : fetchJson(`/agents?brain=${enc}&prompt=0&system=1`),
			fetchJson(`/my-tasks?brain=${enc}`),
			fetchJson(`/tasks/bots?brain=${enc}`),
			fetchJson('/schedules/this-machine'),
		]);
		if (!state || state !== asked) return; // the page closed or reopened while the requests were in flight
		if (res[6]) state.agents = (res[6].agents || res[6] || []).filter((a) => a && a.slug);
		state.brains = ((res[1] && res[1].brains) || []).map((x) => ({
			name: x.label || x.name,
			path: x.path,
			def: x.is_default,
		}));
		state.notify = (res[2] && res[2].notify) || {};
		if (res[8]) state.bots = res[8];
		if (res[9]) state.runsHere = res[9].runs !== false;
		state.ai = buildModel({
			kanban: res[0] || {},
			viec: res[1] || {},
			rems: res[2] || {},
			watch: res[3] || {},
			incidents: res[4] || {},
			loopLog: res[5] || {},
			brain: b,
			bots: state.bots || {},
			agents: state.agents || [],
		});
		state.my = res[7] && res[7].ok ? res[7] : state.my || { tasks: [], projects: [] };
		if (res[7] && res[7].ok) state.ovAdd = 0; // over_clears from the server already counts the ones marked meanwhile
		state.me = buildOwnerModel(
			Object.assign({}, state.my, { gcal: state.gcal || [] }),
			state.ai.today,
			clockOf(new Date()),
		);
		if (!state.calAt || Date.now() - state.calAt > 300000) {
			state.calAt = Date.now();
			loadCalendar();
		}
		hideFolded();
		state.loaded = true;
		rememberView();
	}
	// Read-only Google Calendar events load once the page is up, then the Mine lists draw again.
	async function loadCalendar() {
		const rec = await fetchJson(
			`/my-tasks/calendar?brain=${encodeURIComponent(activeBrain())}&days=14`,
		);
		if (!state || !rec || !rec.connected) return;
		state.gcal = rec.events || [];
		state.me = buildOwnerModel(
			Object.assign({}, state.my, { gcal: state.gcal }),
			state.ai.today,
			clockOf(new Date()),
		);
		hideFolded();
		draw();
	}
	// Model behind the open tab: the owner's lists or Naota's.
	function activeModel() {
		return state.tab === 'me' ? state.me : state.ai;
	}
	function todayIso() {
		return state.ai.today;
	}
	// Items deleted with an undo still pending stay hidden until the server confirms.
	function hideFolded() {
		const markup = state.hidden;
		for (const match of [state.ai, state.me]) {
			if (!match) continue;
			match.items = match.items.filter(
				(one) => !markup[one.id] && !markup[one.id.split(':').slice(0, 2).join(':')],
			);
			match.recurring = match.recurring.filter((rec) => !markup[rec.id]);
		}
	}

	function queuePoll() {
		if (!state) return;
		clearTimeout(state.poll);
		const busy =
			state.ai &&
			(state.ai.items.some((one) => one.st === 'run') ||
				state.ai.recurring.some((rec) => rec.running));
		state.poll = setTimeout(
			async () => {
				if (!state || !document.body.contains(state.root)) return;
				if (
					document.hidden ||
					state.sheet ||
					state.layer ||
					state.sel ||
					(window.NaotaTaskStats && window.NaotaTaskStats.isEditing())
				) {
					queuePoll();
					return;
				}
				await refreshData();
				if (!state) return;
				draw();
				queuePoll();
			},
			busy ? 5000 : 30000,
		);
	}

	// Toast with undo.
	let toastTimer = null;
	function notify(msg, undo) {
		let todo = document.querySelector('.nv-toast');
		if (!todo) {
			todo = document.createElement('div');
			todo.className = 'nv-toast';
			todo.setAttribute('role', 'status');
			document.body.appendChild(todo);
		}
		// Text on the left; Undo and a close button on the right, spaced evenly.
		todo.innerHTML = [
			`<span class="nv-toastt">${escapeHtml(msg)}</span>`,
			`${undo ? `<button type="button" class="nv-undo">${escapeHtml(phrase('nv.undo'))}</button>` : ''}`,
			`<button type="button" class="nv-toastx" aria-label="`,
			`${escapeHtml(phrase('nv.close'))}">${iconSvg('x')}</button>`,
		].join('');
		todo.hidden = false;
		const b = todo.querySelector('.nv-undo');
		if (b)
			b.onclick = () => {
				todo.hidden = true;
				undo();
			};
		todo.querySelector('.nv-toastx').onclick = () => {
			todo.hidden = true;
			clearTimeout(toastTimer);
		};
		clearTimeout(toastTimer);
		toastTimer = setTimeout(
			() => {
				todo.hidden = true;
			},
			undo ? 6000 : 3500,
		);
	}
	// Actions the server cannot reverse wait 6 seconds, so Undo can stop them before the server hears about
	// them.
	function deferWithUndo(id, msg, commit) {
		const page = state;
		page.hidden[id] = 1;
		hideFolded();
		draw();
		let done = false;
		// If the page was left meanwhile, state is null: the commit still goes out, but there is no page to draw
		// into any more (that used to throw "Cannot read properties of null (reading 'hidden')").
		const timer = setTimeout(async () => {
			done = true;
			const rec = await commit();
			delete page.hidden[id];
			if (rec && rec.ok === false) notify(rec.error || phrase('nv.err.generic'));
			if (state !== page) return;
			await refreshData();
			if (state === page) draw();
		}, 6000);
		notify(msg, () => {
			if (done) return;
			clearTimeout(timer);
			delete page.hidden[id];
			if (state === page)
				refreshData().then(() => {
					if (state === page) draw();
				});
		});
	}
	async function runAction(promise, okMsg, undo) {
		// Today's rhythm before the action, so a change worth cheering (clean day, overdue cleared, milestone) can
		// be spotted.
		const b0 = state.me && state.ai ? pulseNow() : null,
			t0 = Number((state.my && state.my.done_total) || 0);
		const rec = await promise;
		if (rec && rec.ok === false) {
			notify(rec.error || phrase('nv.err.generic'));
			return rec;
		}
		await refreshData();
		draw();
		queuePoll();
		if (okMsg)
			notify(
				okMsg,
				undo
					? () => {
							Promise.resolve(undo(rec))
								.then(() => refreshData())
								.then(draw);
						}
					: null,
			);
		state.lastCel = b0 ? cheer(b0, t0) : false;
		return rec;
	}

	// Pieces.
	function botFor(slug) {
		const id = String(slug || '').indexOf('bot:') === 0 ? slug.slice(4) : '';
		return id
			? ((state.bots && state.bots.bots) || []).find((b) => b.id === id) || { id: id, name: id }
			: null;
	}
	function assistantName(slug) {
		if (slug === CORE_SLUG) return 'Naota Core';
		if (slug === 'me') return phrase('nv.me');
		if (botFor(slug)) return botFor(slug).name;
		const a = (state.agents || []).find((x) => x.slug === slug);
		return a ? a.name || slug : slug;
	}
	function avatarHtml(slug, size) {
		const bt = botFor(slug),
			px = size || 18;
		if (bt)
			return [
				`<span class="nv-av nv-botav" style="width:${px}px;height:${px}px">`,
				`${iconSvg(bt.icon || 'headset')}</span>`,
			].join('');
		const a = (state.agents || []).find((x) => x.slug === slug) || { slug: slug };
		if (window.NaotaAvatar && window.NaotaAvatar.html) {
			try {
				return window.NaotaAvatar.html(a, size || 18, 'idle');
			} catch (evt) {
				/* use the fallback below */
			}
		}
		return `<span class="nv-av" style="width:${size || 18}px;height:${size || 18}px"></span>`;
	}
	function projectById(id) {
		return ((state.my && state.my.projects) || []).find((pr) => pr.id === id) || null;
	}
	// Tag chips: one tinted chip per tag, leaving out the tag whose list is open.
	function tagChipHtml(id) {
		const pr = projectById(id);
		return pr
			? `<span class="nv-tagc" style="--tc:${escapeHtml(pr.color)}">${escapeHtml(pr.name)}</span>`
			: '';
	}
	function tagChipsHtml(tags) {
		return (tags || [])
			.filter((x) => state.view !== `proj:${x}`)
			.map(tagChipHtml)
			.join('');
	}
	function tagIconHtml(color) {
		return `<span class="nv-tagic" style="color:${escapeHtml(color)}">${iconSvg('tag')}</span>`;
	}
	function dayTitle(dayIso) {
		const todo = todayIso();
		if (dayIso === todo) return phrase('nv.d.today');
		if (dayIso === shiftDays(todo, 1)) return phrase('nv.d.tom');
		if (dayIso === shiftDays(todo, -1)) return phrase('nv.d.yday');
		const dayVal = new Date(`${dayIso}T12:00:00`);
		return dayVal.toLocaleDateString(uiLocale(), {
			weekday: 'long',
			day: 'numeric',
			month: 'numeric',
		});
	}
	function compactDate(dayIso) {
		const dayVal = new Date(`${dayIso}T12:00:00`);
		return `${dayVal.getDate()}/${dayVal.getMonth() + 1}`;
	}
	function whenLabel(sec) {
		const dayVal = new Date(sec * 1000);
		return `${dayTitle(isoDate(dayVal))}, ${clockOf(dayVal)}`;
	}
	function whenLabelFor(date, time) {
		return date
			? dayTitle(date) + (time ? `, ${time}` : `, ${phrase('nv.f.no_time_low')}`)
			: phrase('nv.d.none');
	}
	function stateIcon(entry) {
		if (entry.st === 'run') return iconSvg('loader-circle', 'nv-spin c-run');
		if (entry.st === 'ask') return iconSvg('circle-alert', 'c-ask');
		if (entry.st === 'calm') return iconSvg('hourglass', 'c-calm');
		if (entry.st === 'done') return iconSvg('circle-check', 'c-ok');
		if (entry.st === 'cancel') return iconSvg('circle-x', 'c-mute');
		return '<span class="nv-ring"></span>';
	}
	function checkHtml(entry) {
		if (entry.st === 'done')
			return [
				`<span class="nv-ck on" data-act="uncheck" data-id="${escapeHtml(entry.id)}`,
				`" role="checkbox" aria-checked="true" tabindex="0" aria-label="`,
				`${escapeHtml(phrase('nv.a.uncheck'))}">${iconSvg('check')}</span>`,
			].join('');
		return [
			`<span class="nv-ck${entry.src === 'mine' && isStarred(entry) ? ' star' : ''}`,
			`" data-act="check" data-id="${escapeHtml(entry.id)}`,
			`" role="checkbox" aria-checked="false" tabindex="0" aria-label="`,
			`${escapeHtml(phrase('nv.a.check', { t: entry.title }))}"></span>`,
		].join('');
	}
	function chipHtml(entry) {
		if (entry.over)
			return [
				`<span class="nv-chip c-over">`,
				`${escapeHtml(phrase('nv.st.over', { d: compactDate(entry.date) }))}</span>`,
			].join('');
		if (entry.unverified && entry.st === 'done')
			return `<span class="nv-chip s-ask">${escapeHtml(phrase('nv.st.unverified'))}</span>`;
		const prop = {
			run: 'nv.st.run',
			ask: 'nv.st.ask',
			calm: 'nv.st.calm',
			queue: 'nv.st.queue',
			cancel: 'nv.st.cancel',
		}[entry.st];
		return prop ? `<span class="nv-chip s-${entry.st}">${escapeHtml(phrase(prop))}</span>` : '';
	}
	function metaLine(entry) {
		const parts = [];
		if (entry.rep) parts.push(iconSvg('repeat') + escapeHtml(entry.rep));
		else if (entry.mode === 'remind')
			parts.push(iconSvg('bell') + escapeHtml(phrase('nv.mode.remind')));
		if (entry.src === 'mine') {
			if (entry.fromNaota)
				parts.push(avatarHtml(CORE_SLUG, 14) + escapeHtml(phrase('nv.from_naota')));
		} else parts.push(avatarHtml(entry.who, 14) + escapeHtml(assistantName(entry.who)));
		if (entry.took)
			parts.push(escapeHtml(phrase('nv.took', { n: Math.max(1, Math.round(entry.took / 60)) })));
		// "Moved n times" shares the tag line, so the chips stay in one compact row.
		const mv =
			entry.src === 'mine' && !CLOSED[entry.st] && entry.raw && (entry.raw.moves || 0) >= 2
				? `<span class="nv-tagc nv-movc">${escapeHtml(phrase('nv.pu.moved_n', { n: entry.raw.moves }))}</span>`
				: '';
		let extra = entry.src === 'mine' ? subtaskBadge(entry) + tagChipsHtml(entry.tags) + mv : '';
		// On a phone everything lines up on the left edge: the time or due date moves out of its own column and
		// starts the meta line.
		const tm = phoneWhenLabel(entry);
		if (
			entry.src === 'mine' &&
			entry.raw &&
			isHabit(entry.raw) &&
			entry.id === `m:${entry.raw.id}`
		) {
			const habitKey = habitDay(entry.raw, todayIso());
			if (habitKey.cur)
				extra = [
					`<span class="nv-hmeta${habitKey.frozen ? ' ice' : ''}" title="`,
					`${escapeHtml(phrase(habitKey.frozen ? 'nv.pu.h_meta_ice' : 'nv.pu.h_meta', { n: habitKey.cur }))}`,
					`">${habitKey.frozen ? iconSvg('snowflake') : FLAME_SVG}${habitKey.cur}</span>${extra}`,
				].join('');
		}
		return parts.length || extra || tm
			? `<div class="nv-meta">${tm}${parts.map((pr) => `<span>${pr}</span>`).join('')}${extra}</div>`
			: '';
	}
	function phoneWhenLabel(entry) {
		if (entry.over && entry.date)
			return [
				`<span class="nv-mtm c-over">${iconSvg('clock-alert')}`,
				`${escapeHtml(phrase('nv.pu.due', { d: compactDate(entry.date) }))}`,
				`${entry.time ? ` ${escapeHtml(entry.time)}` : ''}</span>`,
			].join('');
		return entry.time
			? [
					`<span class="nv-mtm">${iconSvg('clock')}${escapeHtml(entry.time)}`,
					`${entry.end ? `-${escapeHtml(entry.end)}` : ''}</span>`,
				].join('')
			: '';
	}
	function runButtonHtml(entry, phone) {
		if (entry.src === 'mine' || entry.src === 'gcal') return '';
		const className = phone ? 'nv-go' : 'nv-rgo';
		if (entry.st === 'run')
			return [
				`<button type="button" class="${className} busy" data-act="stop" data-id="`,
				`${escapeHtml(entry.id)}" aria-label="${escapeHtml(phrase('nv.a.stop'))}" title="`,
				`${escapeHtml(phrase('nv.a.stop_t'))}">${iconSvg('square')}</button>`,
			].join('');
		if (CLOSED[entry.st] || entry.st === 'ask') return '';
		return [
			`<button type="button" class="${className}" data-act="run" data-id="`,
			`${escapeHtml(entry.id)}" aria-label="${escapeHtml(phrase('nv.a.run'))}" title="`,
			`${escapeHtml(phrase('nv.a.run_t'))}">${iconSvg('play')}</button>`,
		].join('');
	}
	function appointmentColor(entry) {
		if (entry.gcal) return '#4285f4';
		const pr = projectById(entry.proj);
		return pr ? pr.color : 'var(--accent)';
	}
	function clashes(entry) {
		if (!entry.appt || entry.st === 'done' || !entry.time || !entry.end) return false;
		return state.me.items.some(
			(opt) =>
				opt !== entry &&
				opt.appt &&
				opt.st !== 'done' &&
				opt.date === entry.date &&
				opt.time &&
				opt.end &&
				opt.time < entry.end &&
				entry.time < opt.end,
		);
	}
	function appointmentChip(entry) {
		if (entry.live) return `<span class="nv-chip s-run">${escapeHtml(phrase('nv.ap.live'))}</span>`;
		if (entry.st === 'done')
			return `<span class="nv-chip">${escapeHtml(phrase('nv.ap.past'))}</span>`;
		if (clashes(entry))
			return `<span class="nv-chip s-ask">${escapeHtml(phrase('nv.ap.clash'))}</span>`;
		return '';
	}
	// Subtasks of the owner's task. The badge on the row shows done/total and unfolds the list under the row.
	function liveSubtasks(entry) {
		return (
			entry.src === 'mine' &&
			!entry.appt &&
			entry.raw &&
			(entry.raw.subs || []).length &&
			entry.id.indexOf('md:') !== 0
		);
	}
	function subtaskBadge(entry) {
		if (!liveSubtasks(entry)) return '';
		const bucket = entry.raw.subs,
			count = bucket.filter((x) => x.done).length,
			open = !!(state.subOpen || {})[entry.raw.id];
		return [
			`<span class="nv-subb${count === bucket.length ? ' ok' : ''}`,
			`" data-act="subfold" data-id="${escapeHtml(entry.raw.id)}`,
			`" role="button" tabindex="0" aria-expanded="${open}" aria-label="`,
			`${escapeHtml(phrase('nv.sub.fold', { a: count, b: bucket.length }))}">`,
			`${iconSvg('list-checks')}${count}/${bucket.length}`,
			`${iconSvg(open ? 'chevron-up' : 'chevron-down')}</span>`,
		].join('');
	}
	function subtaskRow(todo, one, edit) {
		const x = todo.subs[one];
		const box = [
			`<span class="nv-ck sm${x.done ? ' on' : ''}" data-act="subck" data-id="`,
			`${escapeHtml(todo.id)}" data-v="${one}" role="checkbox" aria-checked="${!!x.done}`,
			`" tabindex="0" aria-label="${escapeHtml(phrase('nv.sub.ck', { t: x.t }))}">`,
			`${x.done ? iconSvg('check') : ''}</span>`,
		].join('');
		if (!edit)
			return [
				`<div class="nv-sub${x.done ? ' done' : ''}">${box}<span class="nv-subt">`,
				`${escapeHtml(x.t)}</span></div>`,
			].join('');
		return [
			`<div class="nv-sub${x.done ? ' done' : ''}">${box}<input class="nv-subt" data-subt="`,
			`${escapeHtml(todo.id)}" data-v="${one}" value="${escapeHtml(x.t)}" aria-label="`,
			`${escapeHtml(phrase('nv.sub.name'))}" enterkeyhint="done">`,
			`<button type="button" class="nv-subx" data-act="subdel" data-id="`,
			`${escapeHtml(todo.id)}" data-v="${one}" aria-label="`,
			`${escapeHtml(phrase('nv.sub.del'))}" title="${escapeHtml(phrase('nv.sub.del'))}">`,
			`${iconSvg('x')}</button></div>`,
		].join('');
	}
	function subtaskToggle(entry) {
		if (!liveSubtasks(entry) || !(state.subOpen || {})[entry.raw.id]) return '';
		const todo = entry.raw;
		return [
			`<div class="nv-subl">`,
			`${subtaskOrder(todo.subs)
				.map((one) => subtaskRow(todo, one, false))
				.join('')}</div>`,
		].join('');
	}
	function subtasksHtml(todo) {
		let bucket = todo.subs || [],
			count = bucket.filter((x) => x.done).length,
			markup = '<div class="nv-sec2 nv-subs">';
		if (bucket.length)
			markup += [
				`<div class="nv-subh">${iconSvg('list-checks')}<span>`,
				`${escapeHtml(phrase('nv.sub.title'))}</span><b>${count}/${bucket.length}</b></div>`,
				`<div class="nv-subbar"><i style="width:${Math.round((count * 100) / bucket.length)}%"></i></div>`,
			].join('');
		markup += subtaskOrder(bucket)
			.map((one) => subtaskRow(todo, one, true))
			.join('');
		return [
			`${markup}<form class="nv-subadd" data-msubadd="${escapeHtml(todo.id)}">`,
			`${iconSvg('plus')}<input placeholder="${escapeHtml(phrase('nv.sub_ph'))}`,
			`" aria-label="${escapeHtml(phrase('nv.sub_ph'))}" enterkeyhint="done"></form></div>`,
		].join('');
	}
	// Under the title: tag chips with "+ Tags", then any links found in the notes.
	function tagLine(todo, target) {
		return [
			`<div class="nv-tagrow">${tagList(todo).map(tagChipHtml).join('')}`,
			`<button type="button" class="nv-tagadd" data-act="tagpick" data-id="`,
			`${escapeHtml(target)}">${iconSvg('plus')}${escapeHtml(phrase('nv.t.add'))}</button></div>`,
		].join('');
	}
	function noteLinksHtml(todo) {
		return [
			`<div class="nv-links">`,
			`${linksInText(todo.notes)
				.map((l) => {
					if (l.wiki)
						return `<a href="#open=${escapeHtml(encodeURIComponent(l.target))}" class="nt-wikilink nv-lnk" data-vault-path="${escapeHtml(l.target)}" title="${escapeHtml(phrase('nv.ln.open', { t: l.target }))}">${iconSvg(linkIconName(l.target))}${escapeHtml(l.label)}</a>`;
					return `<a class="nv-lnk" href="${escapeHtml(l.url)}" target="_blank" rel="noopener" title="${escapeHtml(l.url)}">${iconSvg('link')}${escapeHtml(l.label)}</a>`;
				})
				.join('')}`,
			`<button type="button" class="nv-lnkadd" data-act="notelink" data-id="`,
			`${escapeHtml(todo.id)}">${iconSvg('plus')}${escapeHtml(phrase('nv.ln.add'))}`,
			`</button><label class="nv-lnkadd${state.upBusy === todo.id ? ' busy' : ''}">`,
			`${iconSvg(state.upBusy === todo.id ? 'loader-circle' : 'paperclip', state.upBusy === todo.id ? 'nv-spin' : '')}`,
			`${escapeHtml(phrase(state.upBusy === todo.id ? 'nv.ln.uploading' : 'nv.ln.upload'))}`,
			`<input type="file" multiple hidden data-nfile="${escapeHtml(todo.id)}"`,
			`${state.upBusy ? ' disabled' : ''}></label></div>`,
		].join('');
	}
	function linkIconName(target) {
		if (/\.(png|jpe?g|gif|webp|avif|bmp|svg)$/i.test(target)) return 'image';
		if (!/\.[a-z0-9]{1,6}$/i.test(target) || /\.md$/i.test(target)) return 'file-text';
		return 'paperclip';
	}
	// The brain folder as the Files page names it; searches and uploads use paths below it.
	async function brainRoot() {
		const enc = encodeURIComponent(activeBrain());
		if (state.nlHome == null || state.nlHomeB !== enc) {
			const hl = await fetchJson(`/files/list?brain=${enc}`);
			state.nlHome = (hl && hl.home) || '';
			state.nlHomeB = enc;
		}
		return state.nlHome ? String(state.nlHome).replace(/\\/g, '/').replace(/\/+$/, '') : '';
	}
	// Files dropped into a task's notes are stored for good under task-files/<year-month>/ in the brain
	// (attachments/ is a cache the server empties after 30 days), and the notes get a [[path]] link for each.
	async function uploadNotes(tid, files) {
		const todo = ownerTask(tid);
		if (!todo || !files || !files.length || state.upBusy) return;
		let home = await brainRoot(),
			dir = `task-files/${todayIso().slice(0, 7)}`,
			added = [],
			err = '';
		state.upBusy = tid;
		drawLayer();
		drawPhone();
		for (let one = 0; one < files.length; one++) {
			const fd = new FormData();
			fd.append('file', files[one], files[one].name || 'file');
			fd.append('brain', activeBrain());
			fd.append('path', (home ? `${home}/` : '') + dir);
			try {
				const rec = await fetch('/files/upload', {
						method: 'POST',
						body: fd,
						credentials: 'same-origin',
					}),
					j = await rec.json().catch(() => ({}));
				if (!rec.ok || !j.ok) {
					err = j.error || phrase('nv.err.generic');
					continue;
				}
				let rel = String(j.path || '').replace(/\\/g, '/');
				if (home && rel.indexOf(`${home}/`) === 0) rel = rel.slice(home.length + 1);
				added.push(`[[${rel}]]`);
			} catch (evt) {
				err = String(evt);
			}
		}
		state.upBusy = null;
		if (!added.length) {
			draw();
			notify(err || phrase('nv.err.generic'));
			return;
		}
		const ta = state.root.querySelector(`[data-mnotes="${tid}"]`),
			current = ta ? ta.value : todo.notes || '';
		await runAction(
			ownerCall({
				__url: '/my-tasks/update',
				id: tid,
				notes: current + (current && !/\n$/.test(current) ? '\n' : '') + added.join('\n'),
			}),
			err ? err : phrase('nv.ln.uploaded', { n: added.length }),
		);
	}
	function itemRowHtml(entry) {
		if (entry.appt) {
			const todo = entry.raw,
				ai = appointmentIcons(entry),
				an = (ai.match(/nv-tri1/g) || []).length;
			return [
				`<div class="nv-item"><div class="nv-rw`,
				`${entry.src === 'mine' || entry.gcal ? ` mine" style="--n:${an}` : ''}">`,
				`<button type="button" class="nv-row appt${entry.st === 'done' ? ' done' : ''}`,
				`${entry.live ? ' live' : ''}${state.sel === entry.id ? ' sel' : ''}" data-open="`,
				`${escapeHtml(entry.id)}"><span class="nv-tm">`,
				`${escapeHtml(entry.time || (entry.gcal ? phrase('nv.g.allday') : ''))}`,
				`${entry.end ? `<small>${escapeHtml(entry.end)}</small>` : ''}</span>`,
				`<span class="nv-st"><i class="nv-abar" style="background:`,
				`${escapeHtml(appointmentColor(entry))}"></i></span><span class="nv-body">`,
				`<span class="nv-ti">${escapeHtml(entry.title)}</span><div class="nv-meta">`,
				`${phoneWhenLabel(entry)}`,
				`${entry.gcal ? `<span>${iconSvg('calendar')}${escapeHtml(phrase('nv.g.src'))}</span>` : ''}`,
				`${todo.location ? `<span>${iconSvg('map-pin')}${escapeHtml(todo.location)}</span>` : ''}`,
				`${entry.rep ? `<span>${iconSvg('repeat')}${escapeHtml(entry.rep)}</span>` : ''}`,
				`${todo.remind && todo.remind !== '0' ? `<span>${iconSvg('bell')}${escapeHtml(phrase('nv.ap.before', { n: todo.remind }))}</span>` : ''}`,
				`${todo.prep ? `<span>${avatarHtml(CORE_SLUG, 14)}${escapeHtml(phrase('nv.ap.prep_short'))}</span>` : ''}`,
				`${tagChipsHtml(entry.tags)}</div></span><span class="nv-chipcol">`,
				`${appointmentChip(entry)}</span></button>`,
				`${entry.src === 'mine' || entry.gcal ? `<span class="nv-ra">${ai}</span>` : `<button type="button" class="nv-dots" data-act="menu" data-id="${escapeHtml(entry.id)}" aria-label="${escapeHtml(phrase('nv.a.more'))}">${iconSvg('ellipsis')}</button>`}</div></div>`,
			].join('');
		}
		const time = entry.over
			? [
					`<span class="c-over">${escapeHtml(compactDate(entry.date))}</span>`,
					`${entry.time ? `<small>${escapeHtml(entry.time)}</small>` : ''}`,
				].join('')
			: escapeHtml(entry.time || '');
		const lead =
			entry.src === 'mine'
				? isHabit(entry.raw) && entry.id === `m:${entry.raw.id}`
					? habitCheck(entry.raw)
					: checkHtml(entry)
				: stateIcon(entry);
		const task = isPlainTask(entry) && entry.id.indexOf('md:') !== 0 && !CLOSED[entry.st],
			hOver = habitOverdue(entry);
		// In the overdue box or the Overdue list of the owner's tab the red date on the left already says it, so no
		// "Overdue d/m" chip.
		const chips = (task || hOver) && entry.over && state.inOver ? '' : chipHtml(entry);
		// Bold text only helps when it is rare: priorities, overdue tasks and tasks waiting on the owner.
		const imp = !CLOSED[entry.st] && (isStarred(entry) || entry.over || entry.st === 'ask');
		// Every row keeps its icons against the right edge, with no gap where a row has no star.
		const sb = task ? starButtonHtml(entry) : '';
		return [
			`<div class="nv-item${imp ? ' imp' : ''}${CLOSED[entry.st] ? ' done' : ''}">`,
			`<div class="nv-rw`,
			`${entry.src === 'mine' ? ` mine" style="--n:${(task ? tripleCount(entry) : hOver ? 2 : 0) + (sb ? 1 : 0)}` : ''}`,
			`"><button type="button" class="nv-row${CLOSED[entry.st] ? ' done' : ''}`,
			`${imp ? ' imp' : ''}${state.sel === entry.id ? ' sel' : ''}" data-open="`,
			`${escapeHtml(entry.id)}"><span class="nv-tm">${time}</span><span class="nv-st">`,
			`${lead}</span><span class="nv-body"><span class="nv-ti">${escapeHtml(entry.title)}`,
			`</span>${metaLine(entry)}`,
			`${entry.st === 'ask' && entry.reason ? `<span class="nv-note c-ask">${escapeHtml(entry.reason)}</span>` : ''}`,
			`${entry.unverified && entry.st !== 'calm' && !entry.reason ? `<span class="nv-note c-ask">${escapeHtml(phrase('nv.acc.unverified'))}</span>` : ''}`,
			`${entry.st === 'calm' && entry.reason ? `<span class="nv-note">${escapeHtml(entry.reason)}</span>` : ''}`,
			`</span>${chips ? `<span class="nv-chipcol">${chips}</span>` : ''}</button>`,
			`${
				entry.src === 'mine'
					? `<span class="nv-ra">${task ? tripleIcons(entry) : hOver ? habitOverdueIcons(entry) : ''}${sb}</span>`
					: `${runButtonHtml(entry)}<button type="button" class="nv-dots" data-act="menu" data-id="${escapeHtml(entry.id)}" aria-label="${escapeHtml(phrase('nv.a.more'))}">${iconSvg('ellipsis')}</button>`
			}`,
			`</div>${subtaskToggle(entry)}</div>`,
		].join('');
	}
	// Today's rhythm: the priority star (at most STARS_PER_DAY on its day) and the three ways to deal with an
	// overdue task. The star shows on tasks for today and later; a star on a past day is used up, and an
	// overdue task comes back without one.
	function isStarred(entry) {
		return !!(entry && entry.raw && entry.raw.star && entry.date && entry.date >= todayIso());
	}
	function starButtonHtml(entry) {
		// Repeats and habits get no star: a priority is a choice made for one day, while a repeat returns daily and
		// would hold the day's only star for good. Routines already have their own pull (streak, reminder).
		if (entry.raw.repeat || entry.id.indexOf('mo:') === 0 || entry.id.indexOf('mn:') === 0)
			return '';
		const on = isStarred(entry);
		return [
			`<button type="button" class="nv-starb${on ? ' on' : ''}" data-act="star" data-id="`,
			`${escapeHtml(entry.id)}" aria-pressed="${on}" aria-label="`,
			`${escapeHtml(phrase(on ? 'nv.pu.unstar' : 'nv.pu.star', { t: entry.title }))}`,
			`" title="${escapeHtml(phrase(on ? 'nv.pu.unstar_t' : 'nv.pu.star_t'))}">`,
			`${iconSvg('star')}</button>`,
		].join('');
	}
	// Action icons per row, kept to a minimum. Ticking already means done, so an overdue task only adds Move
	// and Delete as icons left of the star, which keeps the right column aligned. The owner's tab has no "..."
	// menu: edit, give to Naota, move to another brain and delete all live in the task details, one tap away.
	// Every open task of the owner gets Move and Delete; for a repeat, Move and Skip touch only this time while
	// Delete removes the whole series, and a missed time also offers Skip. Appointments behave the same, with
	// Skip this time when they repeat. A calendar event (read only) opens in its own calendar.
	function appointmentIcons(entry) {
		const b = (act_, icon, key, className) =>
			[
				`<button type="button" class="nv-starb nv-tri1${className ? ` ${className}` : ''}`,
				`" data-act="${act_}" data-id="${escapeHtml(entry.id)}" aria-label="`,
				`${escapeHtml(`${phrase(key)}: ${entry.title}`)}" title="${escapeHtml(phrase(key))}">`,
				`${iconSvg(icon)}</button>`,
			].join('');
		if (entry.gcal)
			return entry.raw && /^https:\/\//.test(entry.raw.link || '')
				? b('m-gopen', 'external-link', 'nv.g.open')
				: '';
		if (entry.src !== 'mine' || entry.st === 'done') return '';
		if (entry.raw.repeat)
			return (
				b('tri-skip', 'skip-forward', 'nv.pu.t_skip') +
				b('tri-move', 'calendar', 'nv.pu.t_move_once') +
				b('m-del', 'trash-2', 'nv.pu.t_del_rep', 'bad')
			);
		return b('tri-move', 'calendar', 'nv.pu.t_move') + b('m-del', 'trash-2', 'nv.pu.t_del', 'bad');
	}
	function tripleCount(entry) {
		return entry.raw.repeat ? 3 : 2;
	}
	// A missed session of a habit offers Skip this time and Delete, like any overdue repeat, but no Move: a
	// habit follows its schedule and a one-off copy on another day would not count toward the streak.
	function habitOverdue(entry) {
		return (
			entry.src === 'mine' &&
			entry.over &&
			!CLOSED[entry.st] &&
			!!entry.raw &&
			isHabit(entry.raw) &&
			entry.id.indexOf('mo:') === 0
		);
	}
	function habitOverdueIcons(entry) {
		const b = (act_, icon, key, className) =>
			[
				`<button type="button" class="nv-starb nv-tri1${className ? ` ${className}` : ''}`,
				`" data-act="${act_}" data-id="${escapeHtml(entry.id)}" aria-label="`,
				`${escapeHtml(`${phrase(key)}: ${entry.title}`)}" title="${escapeHtml(phrase(key))}">`,
				`${iconSvg(icon)}</button>`,
			].join('');
		return (
			b('tri-skip', 'skip-forward', 'nv.pu.t_skip') +
			b('m-del', 'trash-2', 'nv.pu.t_del_rep', 'bad')
		);
	}
	function tripleIcons(entry) {
		const b = (act_, icon, key, className) =>
			[
				`<button type="button" class="nv-starb nv-tri1${className ? ` ${className}` : ''}`,
				`" data-act="${act_}" data-id="${escapeHtml(entry.id)}" aria-label="`,
				`${escapeHtml(`${phrase(key)}: ${entry.title}`)}" title="${escapeHtml(phrase(key))}">`,
				`${iconSvg(icon)}</button>`,
			].join('');
		if (entry.raw.repeat)
			return (
				b('tri-skip', 'skip-forward', 'nv.pu.t_skip') +
				b('tri-move', 'calendar', 'nv.pu.t_move_once') +
				b('m-del', 'trash-2', 'nv.pu.t_del_rep', 'bad')
			);
		return b('tri-move', 'calendar', 'nv.pu.t_move') + b('m-del', 'trash-2', 'nv.pu.t_del', 'bad');
	}
	function repeatRowHtml(rec, phone) {
		let lead,
			nextItem,
			sw = '';
		if (rec.src === 'mine' && rec.appt) {
			lead = `<i class="nv-abar" style="background:${escapeHtml(appointmentColor(rec))}"></i>`;
			nextItem = rec.nextDate
				? phrase('nv.rep.next', { t: whenLabelFor(rec.nextDate, rec.time) })
				: '';
		} else if (rec.src === 'mine') {
			lead = rec.doneToday
				? [
						`<span class="nv-ck on" data-act="uncheck" data-id="${escapeHtml(rec.id)}`,
						`" role="checkbox" aria-checked="true" tabindex="0" aria-label="`,
						`${escapeHtml(phrase('nv.a.uncheck'))}">${iconSvg('check')}</span>`,
					].join('')
				: [
						`<span class="nv-ck" data-act="check" data-id="${escapeHtml(rec.id)}`,
						`" role="checkbox" aria-checked="false" tabindex="0" aria-label="`,
						`${escapeHtml(phrase('nv.a.check', { t: rec.title }))}"></span>`,
					].join('');
			nextItem = rec.doneToday
				? phrase('nv.rep.done_today') +
					(rec.nextDate
						? ` · ${phrase('nv.rep.next', { t: whenLabelFor(nextAfterNow(rec), rec.time) })}`
						: '')
				: rec.nextDate
					? phrase('nv.rep.next', { t: whenLabelFor(rec.nextDate, rec.time) })
					: '';
		} else {
			lead = rec.running
				? [
						`<button type="button" class="${phone ? 'nv-go' : 'nv-rgo'}`,
						` busy" data-act="rstop" data-id="${escapeHtml(rec.id)}" aria-label="`,
						`${escapeHtml(phrase('nv.a.stop'))}" title="${escapeHtml(phrase('nv.a.stop_t'))}">`,
						`${iconSvg('square')}</button>`,
					].join('')
				: [
						`<button type="button" class="${phone ? 'nv-go' : 'nv-rgo'}`,
						`" data-act="rrun" data-id="${escapeHtml(rec.id)}" aria-label="`,
						`${escapeHtml(phrase('nv.a.run'))}" title="`,
						`${escapeHtml(rec.on ? phrase('nv.a.run_t') : phrase('nv.a.off'))}"`,
						`${rec.on ? '' : ' disabled'}>${iconSvg('play')}</button>`,
					].join('');
			nextItem = !rec.on
				? phrase('nv.rep.off')
				: rec.running
					? phrase('nv.st.run')
					: rec.next
						? phrase('nv.rep.next', { t: whenLabel(rec.next) })
						: '';
			sw = [
				`<button type="button" class="nv-sw" role="switch" aria-checked="${rec.on}`,
				`" aria-label="${escapeHtml(rec.on ? phrase('nv.a.pause') : phrase('nv.a.resume'))}`,
				`" data-act="rtog" data-id="${escapeHtml(rec.id)}"><span></span></button>`,
			].join('');
		}
		return [
			`<div class="nv-rrow${rec.on ? '' : ' off'}">${lead}`,
			`<button type="button" class="nv-grow" data-open="${escapeHtml(rec.id)}">`,
			`<span class="nv-ti">${escapeHtml(rec.title)}</span><span class="nv-sc">`,
			`${escapeHtml(rec.sc)}</span><span class="nv-nx">${escapeHtml(nextItem)}</span>`,
			`</button>${sw}`,
			`${rec.src === 'mine' ? '' : `<button type="button" class="nv-dots" data-act="menu" data-id="${escapeHtml(rec.id)}" aria-label="${escapeHtml(phrase('nv.a.more'))}">${iconSvg('ellipsis')}</button>`}</div>`,
		].join('');
	}
	function nextAfterNow(rec) {
		const todo = rec.raw;
		return (
			nextOccurrence(todo.repeat, todo.date || todayIso(), shiftDays(todayIso(), 1)) || rec.nextDate
		);
	}
	function byDayGroups(list, desc) {
		const grp = {},
			keys = [];
		for (const one of list) {
			let prop = one.date || '~';
			if (!grp[prop]) {
				grp[prop] = [];
				keys.push(prop);
			}
			grp[prop].push(one);
		}
		keys.sort();
		if (desc) keys.reverse();
		return keys.map((prop) => [prop, grp[prop].sort(compareByTime)]);
	}
	function dayHeadHtml(prop, extra) {
		return [
			`<div class="nv-day">`,
			`${prop === '~' ? escapeHtml(phrase('nv.d.none')) : `${escapeHtml(dayTitle(prop))} <span>${escapeHtml(compactDate(prop))}</span>`}`,
			`${extra || ''}</div>`,
		].join('');
	}

	// List views.
	function searchText() {
		return (state.q || '').trim().toLowerCase();
	}
	function matchesSearch(entry) {
		const str = searchText();
		return (
			!str ||
			`${entry.title} ${entry.desc || ''} ${assistantName(entry.who)}`.toLowerCase().indexOf(str) >=
				0
		);
	}
	function visibleItems(list) {
		return activeModel().items.filter(
			(one) => belongsToList(one, list, todayIso()) && matchesSearch(one),
		);
	}
	function activeLists() {
		return state.tab === 'me' ? OWNER_LISTS : NAOTA_LISTS;
	}
	// The "Move all to today" button is gone: each overdue task of the owner is handled on its own (done, moved
	// or deleted).
	function overdueButton() {
		return '';
	}
	function overdueBlock() {
		const bucket = visibleItems('over');
		if (!bucket.length) return '';
		if (state.tab === 'me') {
			state.inOver = true;
			const rows = bucket.sort(compareByTime).map(itemRowHtml).join('');
			state.inOver = false;
			return [
				`<div class="nv-overbox"><div class="nv-day over-h">${iconSvg('clock-alert')}`,
				`${escapeHtml(phrase('nv.l.over'))} <span>${bucket.length}</span></div>`,
				`<div class="nv-oversub">${escapeHtml(phrase('nv.pu.over_sub'))}</div>${rows}</div>`,
			].join('');
		}
		return [
			`<div class="nv-day over-h">${escapeHtml(phrase('nv.l.over'))} <span>${bucket.length}`,
			`</span></div>${bucket.sort(compareByTime).map(itemRowHtml).join('')}`,
		].join('');
	}
	function viewHeading(v) {
		if (v === 'stats') return phrase(state.tab === 'me' ? 'nv.sta.title_me' : 'nv.sta.title_ai');
		if (v.indexOf('who:') === 0) return assistantName(v.slice(4));
		if (v.indexOf('proj:') === 0) {
			const pr = projectById(v.slice(5));
			return pr ? pr.name : '';
		}
		const bucket = activeLists().find((x) => x[0] === v);
		return bucket ? phrase(bucket[2]) : '';
	}
	function emptyTextKey(v) {
		if (state.tab === 'me')
			return (
				{
					today: 'nv.empty.me_today',
					over: 'nv.empty.over',
					rep: 'nv.empty.me_rep',
					done: 'nv.empty.done',
					nodate: 'nv.empty.nodate',
				}[v] || 'nv.empty.list'
			);
		return (
			{
				today: 'nv.empty.today',
				over: 'nv.empty.over',
				rep: 'nv.empty.rep',
				done: 'nv.empty.done',
			}[v] || 'nv.empty.list'
		);
	}
	function statsContext() {
		return {
			tab: state.tab,
			brain: activeBrain(),
			redraw: () => {
				if (state) draw();
			},
			avatar: avatarHtml,
		};
	}
	// Reminders and loops are shared by every machine; this switch, stored per machine, keeps them from firing
	// on this one as well.
	function currentRowHtml() {
		const on = state.runsHere !== false;
		return [
			`<div class="nv-ask" role="status">${iconSvg(on ? 'play' : 'pause', 'c-ask')}`,
			`<span class="nv-ask-t">${escapeHtml(phrase(on ? 'nv.here.on' : 'nv.here.off'))}`,
			`</span><button type="button" class="nv-btn sm" data-act="here" data-v="`,
			`${on ? '0' : '1'}">${escapeHtml(phrase(on ? 'nv.here.stop' : 'nv.here.start'))}</button></div>`,
		].join('');
	}
	function listViewHtml(v) {
		let markup = [
			`<div class="nv-vh"><h2>${escapeHtml(viewHeading(v))}</h2>`,
			`${v === 'over' ? overdueButton() : ''}</div>`,
		].join('');
		const me = state.tab === 'me';
		if (me && v !== 'habit' && v !== 'stats') markup += pulseCardHtml(v);
		const empty =
			me && v !== 'done' && v !== 'rep'
				? emptyOwnerHtml(v)
				: `<div class="nv-empty">${escapeHtml(phrase(emptyTextKey(v)))}</div>`;
		if (v === 'rep') {
			const R = compareRepeats(
				activeModel().recurring.filter(
					(rec) =>
						!rec.habit && (!searchText() || rec.title.toLowerCase().indexOf(searchText()) >= 0),
				),
			);
			if (!me) markup += currentRowHtml();
			return markup + (R.length ? R.map((rec) => repeatRowHtml(rec)).join('') : empty);
		}
		if (v === 'habit') return markup + habitListHtml();
		if (v === 'stats')
			return markup + (window.NaotaTaskStats ? window.NaotaTaskStats.html(statsContext()) : '');
		if (v === 'err') return markup + failuresHtml();
		if (v === 'log') return markup + logListHtml();
		if (v === 'today') {
			let T = visibleItems('today'),
				open = T.filter((one) => !CLOSED[one.st]),
				done = T.filter((one) => CLOSED[one.st]);
			markup += overdueBlock();
			// Starred tasks of today come first, then everything else.
			const stars = me ? open.filter(isStarred).sort(compareByTime) : [];
			open = open.filter((one) => stars.indexOf(one) < 0);
			if (stars.length)
				markup += [
					`<div class="nv-day nv-gstar">${iconSvg('star')}${escapeHtml(phrase('nv.pu.g_star'))}`,
					` <span>${stars.length}</span></div>${stars.map(itemRowHtml).join('')}`,
				].join('');
			const plan = open.filter((one) => !one.time),
				timed = open.filter((one) => one.time);
			if (plan.length && timed.length)
				markup += [
					`<div class="nv-day">${escapeHtml(phrase('nv.d.in_day'))}</div>`,
					`${plan.map(itemRowHtml).join('')}<div class="nv-day">`,
					`${escapeHtml(phrase('nv.d.timed'))}</div>`,
					`${timed.sort(compareByTime).map(itemRowHtml).join('')}`,
				].join('');
			else if (open.length)
				markup +=
					(stars.length ? `<div class="nv-day">${escapeHtml(phrase('nv.pu.g_rest'))}</div>` : '') +
					open.sort(compareByTime).map(itemRowHtml).join('');
			else if (!stars.length && !(me && visibleItems('over').length)) markup += empty;
			// Today holds only habits and no task: still offer something to do.
			if (me && open.length && !T.some(isPlainTask) && !visibleItems('over').length)
				markup += empty;
			if (
				me &&
				!open.length &&
				!stars.length &&
				visibleItems('over').length === 0 &&
				T.some(isPlainTask)
			)
				markup += cleanDayCard();
			if (done.length)
				markup += [
					`<button type="button" class="nv-fold" data-act="fold" aria-expanded="`,
					`${!!state.showDone}">${iconSvg('chevron-right')}`,
					`${escapeHtml(phrase('nv.done_n', { n: done.length }))}</button>`,
					`${state.showDone ? done.sort(compareByTime).map(itemRowHtml).join('') : ''}`,
				].join('');
			return markup;
		}
		if (v === 'done') {
			const D = visibleItems('done');
			return (
				markup +
				(D.length
					? byDayGroups(D, true)
							.map((grp) => dayHeadHtml(grp[0]) + grp[1].map(itemRowHtml).join(''))
							.join('')
					: empty)
			);
		}
		if (v === 'nodate') {
			const N = visibleItems('nodate');
			return markup + (N.length ? N.map(itemRowHtml).join('') : empty);
		}
		let bucket = visibleItems(v);
		if (v === 'all') {
			markup += overdueBlock();
			bucket = bucket.filter((one) => !one.over);
		}
		if (v === 'over') {
			state.inOver = me;
			const oh = bucket.length
				? byDayGroups(bucket)
						.map((grp) => dayHeadHtml(grp[0]) + grp[1].map(itemRowHtml).join(''))
						.join('')
				: me
					? overdueClearedCard()
					: empty;
			state.inOver = false;
			return markup + oh;
		}
		if (!bucket.length && !(v === 'all' && visibleItems('over').length)) return markup + empty;
		return (
			markup +
			byDayGroups(bucket)
				.map((grp) => dayHeadHtml(grp[0]) + grp[1].map(itemRowHtml).join(''))
				.join('')
		);
	}
	function compareRepeats(list) {
		if (state.tab !== 'me') return compareTimeline(list);
		return list.slice().sort((a, b) => {
			const keyA = (a.nextDate || '9999') + (a.time || '99'),
				keyB = (b.nextDate || '9999') + (b.time || '99');
			return keyA < keyB ? -1 : keyA > keyB ? 1 : 0;
		});
	}
	function failuresHtml() {
		const open = state.ai.fails.filter((file) => file.open),
			past = state.ai.fails.filter((file) => !file.open && file.at > state.ai.now - 7 * 86400);
		let markup = `<div class="nv-day">${escapeHtml(phrase('nv.err.open'))} <span>${open.length}</span></div>`;
		markup += open.length
			? open.map(failureRowHtml).join('')
			: `<div class="nv-empty">${escapeHtml(phrase('nv.err.none'))}</div>`;
		markup += `<div class="nv-day">${escapeHtml(phrase('nv.err.past'))}</div>`;
		markup += past.length
			? past.map(failureRowHtml).join('')
			: `<div class="nv-empty">${escapeHtml(phrase('nv.err.none_past'))}</div>`;
		return markup;
	}
	function failureRowHtml(file) {
		const when = new Date(file.at * 1000);
		return [
			`<div class="nv-frow"`,
			`${file.ref ? ` data-open="${escapeHtml(file.ref)}" role="button" tabindex="0"` : ''}`,
			`>${file.open ? iconSvg('circle-alert', 'c-ask') : iconSvg('circle-check', 'c-ok')}`,
			`<span class="nv-body"><span class="nv-ti">${escapeHtml(file.title)}</span>`,
			`<span class="nv-note">${escapeHtml(file.why)}</span>`,
			`${file.self ? `<span class="nv-note">${escapeHtml(phrase('nv.err.self'))}</span>` : ''}`,
			`</span><span class="nv-when">`,
			`${escapeHtml(`${dayTitle(isoDate(when))} ${clockOf(when)}`)}</span>`,
			`${file.inc && file.open ? `<button type="button" class="nv-btn sm" data-act="resolve" data-id="${escapeHtml(file.inc)}">${escapeHtml(phrase('nv.a.resolve'))}</button>` : ''}</div>`,
		].join('');
	}
	function logListHtml() {
		const bucket = state.ai.log
			.slice(0, 80)
			.filter(
				(evt) =>
					!searchText() || `${evt.title} ${evt.text}`.toLowerCase().indexOf(searchText()) >= 0,
			);
		if (!bucket.length) return `<div class="nv-empty">${escapeHtml(phrase('nv.empty.log'))}</div>`;
		return bucket
			.map((evt) => {
				const when = evt.at
					? (() => {
							const dayVal = new Date(evt.at * 1000);
							return `${dayTitle(isoDate(dayVal))} ${clockOf(dayVal)}`;
						})()
					: evt.when || '';
				return [
					`<details class="nv-log"><summary>`,
					`${evt.ok ? iconSvg('circle-check', 'c-ok') : iconSvg('circle-alert', 'c-ask')}`,
					`<span class="nv-ti">${escapeHtml(evt.title)}</span><span class="nv-when">`,
					`${escapeHtml(when)}</span></summary><div class="nv-logtx">`,
					`${escapeHtml(evt.text || phrase('nv.log.empty'))}</div></details>`,
				].join('');
			})
			.join('');
	}
	function questionBarHtml() {
		if (state.tab === 'me') return '';
		let A = state.ai.ask,
			markup = '';
		if (A.length) {
			const a = A[0];
			markup += [
				`<div class="nv-ask" role="status">${iconSvg('circle-alert', 'c-ask')}`,
				`<button type="button" class="nv-ask-t" data-open="${escapeHtml(a.id)}"><b>`,
				`${escapeHtml(a.title)}:</b> ${escapeHtml(a.reason || phrase('nv.st.ask'))}</button>`,
				`${A.length > 1 ? `<span class="nv-ask-n">+${A.length - 1}</span>` : ''}</div>`,
			].join('');
		}
		// Without a report channel, reminders and loops still run on time but nobody sees their results, so warn
		// about it.
		const nt = state.notify || {},
			bad = nt.ok === false,
			warn = !bad && nt.warn;
		if ((bad || warn) && state.ai.recurring.length) {
			markup += [
				`<div class="nv-ask" role="alert">${iconSvg('triangle-alert', 'c-ask')}`,
				`<span class="nv-ask-t"><b>`,
				`${escapeHtml(phrase(bad ? 'nv.nochan.head' : 'nv.chanerr.head'))}:</b> `,
				`${escapeHtml(bad ? nt.error || phrase('nv.nochan.body') : nt.warn)}</span>`,
				`<button type="button" class="nv-btn sm" data-act="gochan">`,
				`${escapeHtml(phrase('nv.nochan.go'))}</button></div>`,
			].join('');
		}
		if (state.ai.orch === 'off' && state.ai.waiting) {
			markup += [
				`<div class="nv-ask" role="status">${iconSvg('pause', 'c-ask')}`,
				`<span class="nv-ask-t">`,
				`${escapeHtml(phrase('nv.orch.waiting', { n: state.ai.waiting }))}</span>`,
				`<button type="button" class="nv-btn sm pri" data-act="orch" data-v="auto">`,
				`${escapeHtml(phrase('nv.orch.on'))}</button></div>`,
			].join('');
		}
		return markup;
	}

	// Side column.
	function listCounts() {
		const ch = {};
		for (const bucket of activeLists()) {
			let v = bucket[0];
			ch[v] =
				v === 'habit'
					? activeModel().recurring.filter((rec) => rec.habit).length
					: v === 'rep'
						? activeModel().recurring.filter((rec) => rec.on && !rec.habit).length
						: v === 'err'
							? state.ai.fails.filter((file) => file.open).length
							: v === 'log'
								? ''
								: v === 'done'
									? visibleItems('done').length
									: visibleItems(v).filter((one) => !CLOSED[one.st]).length;
		}
		return ch;
	}
	function pinnedLists(kind) {
		try {
			return JSON.parse(readStored(`pins.${kind}`, '[]')) || [];
		} catch (evt) {
			return [];
		}
	}
	function assistantEntries() {
		const P = pinnedLists('who'),
			busy = {};
		for (const one of state.ai.items) {
			if (!CLOSED[one.st]) busy[one.who] = (busy[one.who] || 0) + 1;
		}
		const A = (state.agents || []).slice();
		if (!A.some((a) => a.slug === CORE_SLUG)) A.unshift({ slug: CORE_SLUG, name: 'Naota Core' });
		// A chatbot whose assistant is missing from this brain gets a row of its own once it owns a job.
		const owned = {};
		for (const one of state.ai.items.concat(state.ai.recurring)) {
			owned[one.who] = 1;
		}
		for (const b of (state.bots && state.bots.bots) || []) {
			if (owned[`bot:${b.id}`]) A.push({ slug: `bot:${b.id}`, name: b.name });
		}
		A.sort(
			(a, b) =>
				(P.indexOf(b.slug) >= 0) - (P.indexOf(a.slug) >= 0) ||
				(busy[b.slug] || 0) - (busy[a.slug] || 0),
		);
		return {
			list: A.map((a) => ({
				id: a.slug,
				name: a.name || a.slug,
				n: busy[a.slug] || 0,
				pin: P.indexOf(a.slug) >= 0,
				view: `who:${a.slug}`,
				mark: avatarHtml(a.slug, 18),
			})),
		};
	}
	function projectEntries() {
		const busy = {};
		for (const one of state.me.items) {
			if (!CLOSED[one.st] && one.proj) busy[one.proj] = (busy[one.proj] || 0) + 1;
		}
		const P = ((state.my && state.my.projects) || [])
			.filter((pr) => !state.hidden[`p:${pr.id}`])
			.slice();
		P.sort((a, b) => !!b.pinned - !!a.pinned || (a.order || 0) - (b.order || 0));
		return {
			list: P.map((pr) => ({
				id: pr.id,
				name: pr.name,
				n: busy[pr.id] || 0,
				pin: !!pr.pinned,
				view: `proj:${pr.id}`,
				mark: tagIconHtml(pr.color),
				proj: true,
			})),
		};
	}
	function sideGroupHtml(phone) {
		const me = state.tab === 'me',
			G = me ? projectEntries() : assistantEntries(),
			more = me ? state.moreProj : state.moreWho,
			shown = more ? G.list : G.list.slice(0, LIST_STEP);
		let markup = [
			`<div class="nv-sec"><span>`,
			`${escapeHtml(me ? phrase('nv.projects') : phrase('nv.agents'))}</span>`,
			`${me ? `<button type="button" class="nv-secb" data-act="pnew" aria-label="${escapeHtml(phrase('nv.p.new'))}" title="${escapeHtml(phrase('nv.p.new'))}">${iconSvg('plus')}</button>` : ''}</div>`,
		].join('');
		if (phone) markup += '<div class="nv-pcards">';
		markup += shown
			.map((x) => {
				if (phone)
					return [
						`<button type="button" class="nv-pl" data-pl="${escapeHtml(x.view)}">${x.mark}`,
						`<span class="nv-lbl">${escapeHtml(x.name)}</span><span class="nv-n">${x.n || ''}`,
						`</span>${iconSvg('chevron-right', 'nv-chev')}</button>`,
					].join('');
				return [
					`<div class="nv-lirow"`,
					`${x.proj ? ` draggable="true" data-tagdrag="${escapeHtml(x.id)}"` : ''}>`,
					`<button type="button" class="nv-li${state.view === x.view ? ' on' : ''}" data-view="`,
					`${escapeHtml(x.view)}">${x.mark}<span class="nv-lbl">${escapeHtml(x.name)}</span>`,
					`<span class="nv-n">${x.n || ''}</span></button><button type="button" class="nv-pin`,
					`${x.pin ? ' on' : ''}" data-act="pin" data-id="${escapeHtml(x.id)}" data-v="`,
					`${x.proj ? 'proj' : 'who'}" aria-pressed="${x.pin}" aria-label="`,
					`${escapeHtml(x.pin ? phrase('nv.a.unpin') : phrase('nv.a.pin'))}">${iconSvg('pin')}`,
					`</button>`,
					`${x.proj ? `<button type="button" class="nv-pin" data-act="pmenu" data-id="${escapeHtml(x.id)}" aria-label="${escapeHtml(phrase('nv.a.more'))}">${iconSvg('ellipsis')}</button>` : ''}</div>`,
				].join('');
			})
			.join('');
		if (phone) markup += '</div>';
		if (me && !G.list.length)
			markup += [
				`<button type="button" class="nv-more" data-act="pnew">${iconSvg('plus')}<span>`,
				`${escapeHtml(phrase('nv.p.new'))}</span></button>`,
			].join('');
		if (G.list.length > LIST_STEP)
			markup += [
				`<button type="button" class="nv-more" data-act="${me ? 'moreproj' : 'morewho'}">`,
				`${iconSvg(more ? 'chevron-up' : 'chevron-down')}<span>`,
				`${escapeHtml(more ? phrase('nv.less') : phrase('nv.more_n', { n: G.list.length - LIST_STEP }))}`,
				`</span></button>`,
			].join('');
		if (!me)
			markup += [
				`<div class="nv-orch"><span>${iconSvg('bot')}${escapeHtml(phrase('nv.orch.label'))}`,
				`</span><button type="button" class="nv-sw" role="switch" aria-checked="`,
				`${state.ai.orch !== 'off'}" aria-label="${escapeHtml(phrase('nv.orch.label'))}`,
				`" data-act="orch" data-v="${state.ai.orch === 'off' ? 'auto' : 'off'}"><span></span></button></div>`,
			].join('');
		return markup;
	}
	function sideColumnHtml() {
		const ch = listCounts();
		let markup = `<div class="nv-title">${escapeHtml(phrase('nv.title'))}</div>`;
		markup += activeLists()
			.map((bucket) => {
				const count = ch[bucket[0]];
				return [
					`<button type="button" class="nv-li${state.view === bucket[0] ? ' on' : ''}`,
					`" data-view="${bucket[0]}">${iconSvg(bucket[1], bucket[3])}<span class="nv-lbl">`,
					`${escapeHtml(phrase(bucket[2]))}</span><span class="nv-n`,
					`${(bucket[0] === 'over' || bucket[0] === 'err') && count ? ' warn' : ''}">`,
					`${count || ''}</span></button>`,
				].join('');
			})
			.join('');
		// Stats sits below the lists of both tabs.
		markup += [
			`<div class="nv-sep"></div><button type="button" class="nv-li`,
			`${state.view === 'stats' ? ' on' : ''}" data-view="stats">`,
			`${iconSvg('chart-column', state.tab === 'me' ? 'c-stme' : 'c-stai')}`,
			`<span class="nv-lbl">${escapeHtml(phrase('nv.sta.menu'))}</span></button>`,
		].join('');
		return markup + sideGroupHtml(false);
	}
	function tabRowHtml() {
		const nMe = state.me.items.filter(
			(one) => !CLOSED[one.st] && !one.over && (one.date === todayIso() || !one.date),
		).length;
		const nAi = state.ai.items.filter((one) => !CLOSED[one.st]).length;
		return (
			'<div class="nv-tabs" role="tablist">' +
			// Naota's tab comes first so the page opens on what Naota is doing, then the owner's.
			'<button type="button" role="tab" data-act="tab" data-v="ai" aria-selected="' +
			(state.tab === 'ai') +
			'" class="' +
			(state.tab === 'ai' ? 'on' : '') +
			'">' +
			avatarHtml(CORE_SLUG, 18) +
			'<span>' +
			escapeHtml(phrase('nv.tab.ai')) +
			'</span><span class="nv-n">' +
			nAi +
			'</span></button>' +
			'<button type="button" role="tab" data-act="tab" data-v="me" aria-selected="' +
			(state.tab === 'me') +
			'" class="' +
			(state.tab === 'me' ? 'on' : '') +
			'">' +
			iconSvg('circle-user') +
			'<span>' +
			escapeHtml(phrase('nv.tab.me')) +
			'</span><span class="nv-n">' +
			nMe +
			'</span></button></div>'
		);
	}
	// Redraw only what changed, and only the layout on screen (2026-11-13). On a CPU as slow as a phone's, with
	// 170 tasks, one full draw wrote 340 KB of HTML and froze the page for about 0.39 s. The page used to draw
	// twice on each visit (last visit's copy, then the nearly identical fresh data), again on every poll (30 s,
	// or 5 s while a task runs), and built both the wide and the phone layout although only one is visible.
	// patchHtml(node, html) skips the write only when `html` equals what the previous draw put into `node` AND
	// nothing touched the page since. That second condition matters: a click may update the page by hand ahead
	// of the server (ticking a checkbox), and the next draw has to restore the server's truth even when its
	// HTML has not changed. Every click, key, edit, drop or paste inside the page sets state.touched (see
	// mountPage), so only passive draws (the poll, the fresh data behind the instant draw) may skip. `keep`
	// marks a list: the task at the top of the screen stays put across the write (see keepRowInView).
	function patchHtml(node, html, keep) {
		if (!node) return false;
		if (!state.touched && node.__nvHtml === html) return false;
		const at = keep ? keepRowInView(node) : null;
		node.innerHTML = html;
		node.__nvHtml = html;
		if (at) scrollBackToRow(node, at);
		return true;
	}
	// A redraw replaces every card. Cards above the viewport then take the placeholder height tasks.css gives
	// undrawn cards (content-visibility) instead of their real height, so a list scrolled halfway would jump.
	// The first visible task is therefore recorded before the write and scrolled back to the same height
	// afterwards. Nothing is needed while the top of the list is visible, which is the common case.
	function scrollParent(node) {
		for (let pr = node.parentElement; pr; pr = pr.parentElement) {
			const opt = getComputedStyle(pr).overflowY;
			if ((opt === 'auto' || opt === 'scroll') && pr.scrollHeight > pr.clientHeight + 1) return pr;
		}
		return null; // the window itself scrolls
	}
	function keepRowInView(node) {
		if (!node.getBoundingClientRect || typeof getComputedStyle !== 'function') return null;
		const sc = scrollParent(node),
			edge = sc ? sc.getBoundingClientRect().top : 0;
		if (node.getBoundingClientRect().top >= edge) return null;
		let rows = node.querySelectorAll('[data-open]'),
			lo = 0,
			hi = rows.length - 1,
			hit = -1;
		while (lo <= hi) {
			// rows are in order: binary search for the first one reaching below the top edge
			const mid = (lo + hi) >> 1;
			if (rows[mid].getBoundingClientRect().bottom > edge) {
				hit = mid;
				hi = mid - 1;
			} else lo = mid + 1;
		}
		if (hit < 0) return null;
		let id = rows[hit].getAttribute('data-open'),
			nth = 0;
		for (let one = 0; one < hit; one++) if (rows[one].getAttribute('data-open') === id) nth++; // one task can appear twice
		return { sc: sc, id: id, nth: nth, y: rows[hit].getBoundingClientRect().top };
	}
	function scrollBackToRow(node, at) {
		let rows = node.querySelectorAll('[data-open]'),
			seen = 0;
		for (let one = 0; one < rows.length; one++) {
			if (rows[one].getAttribute('data-open') !== at.id) continue;
			if (seen++ < at.nth) continue;
			const dayVal = rows[one].getBoundingClientRect().top - at.y;
			if (Math.abs(dayVal) >= 1) {
				if (at.sc) at.sc.scrollTop += dayVal;
				else window.scrollBy(0, dayVal);
			}
			return;
		}
	}
	const SEARCH_DELAY_MS = 110;
	// Width where tasks.css switches between .nv-desk and .nv-phone.
	function phoneLayout() {
		return window.innerWidth <= 760;
	}
	function drawDesktop() {
		const D = state.root.querySelector('.nv-desk');
		patchHtml(D.querySelector('.nv-side'), sideColumnHtml());
		patchHtml(D.querySelector('.nv-top'), tabRowHtml());
		patchHtml(D.querySelector('.nv-askbox'), questionBarHtml());
		D.querySelector('.nv-search').hidden = state.view === 'stats'; // Stats has nothing to search
		patchHtml(D.querySelector('.nv-view'), listViewHtml(state.view), true);
		fitSideColumn();
	}
	// The hidden layout stays empty, so there is no second copy of the list to build, parse and hold in memory.
	function resetDesktop() {
		const D = state.root.querySelector('.nv-desk');
		patchHtml(D.querySelector('.nv-side'), '');
		patchHtml(D.querySelector('.nv-view'), '');
	}
	function resetPhone() {
		patchHtml(state.root.querySelector('.nv-phone .nv-pbody'), '');
	}
	function fitSideColumn() {
		const str = state && state.root.querySelector('.nv-side');
		if (!str || window.innerWidth <= 760) return;
		const top = str.getBoundingClientRect().top;
		str.style.maxHeight = `${window.innerHeight - Math.max(12, top) - 12}px`;
	}

	// Phone.
	function phoneScreenHtml() {
		const P = state.phone;
		const bar = (title, more) =>
			[
				`<div class="nv-pbar">`,
				`<button type="button" class="nv-back" data-pback="1" aria-label="`,
				`${escapeHtml(phrase('nv.back'))}">${iconSvg('chevron-left')}</button>`,
				`<span class="nv-ptitle">${escapeHtml(title)}</span>${more || '<span></span>'}</div>`,
			].join('');
		if (P.screen === 'detail') {
			const entry = findItem(P.id);
			const more = entry
				? [
						`<button type="button" class="nv-back" data-act="menu" data-id="`,
						`${escapeHtml(entry.id)}" aria-label="${escapeHtml(phrase('nv.a.more'))}">`,
						`${iconSvg('ellipsis')}</button>`,
					].join('')
				: '';
			return [
				`${bar(entry ? (entry.src === 'gcal' ? phrase('nv.g.src') : entry.src === 'mine' ? (projectById(entry.proj) || {}).name || phrase('nv.tab.me') : assistantName(entry.who)) : '', more)}`,
				`<div class="nv-ppad">${entry ? detailPaneHtml(entry, true) : ''}</div>`,
			].join('');
		}
		if (P.screen === 'list') {
			const body = listViewHtml(P.list).replace(/^<div class="nv-vh">[\s\S]*?<\/div>/, '');
			return [
				`${bar(viewHeading(P.list))}<div class="nv-ppad">`,
				`${P.list === 'over' ? overdueButton() : ''}${body}</div>`,
			].join('');
		}
		const ch = listCounts();
		let markup = [
			`<div class="nv-ppad">${questionBarHtml()}`,
			`${state.tab === 'me' ? pulseCardHtml('home') : ''}<div class="nv-pcards">`,
		].join('');
		markup += [
			`${activeLists()
				.map(
					(bucket) =>
						`<button type="button" class="nv-pl" data-pl="${bucket[0]}">${iconSvg(bucket[1], bucket[3])}<span class="nv-lbl">${escapeHtml(phrase(bucket[2]))}</span><span class="nv-n">${ch[bucket[0]] || ''}</span>${iconSvg('chevron-right', 'nv-chev')}</button>`,
				)
				.join('')}`,
			`<button type="button" class="nv-pl" data-pl="stats">`,
			`${iconSvg('chart-column', state.tab === 'me' ? 'c-stme' : 'c-stai')}`,
			`<span class="nv-lbl">${escapeHtml(phrase('nv.sta.menu'))}</span><span class="nv-n">`,
			`</span>${iconSvg('chevron-right', 'nv-chev')}</button>`,
		].join('');
		return `${markup}</div>${sideGroupHtml(true)}</div>`;
	}
	function drawPhone() {
		const node = state.root.querySelector('.nv-phone');
		patchHtml(node.querySelector('.nv-ptabs'), tabRowHtml());
		patchHtml(node.querySelector('.nv-pbody'), phoneScreenHtml(), true);
		const te = node.querySelector('.nv-titleed');
		if (te) fitTextarea(te);
	}

	// Details.
	function findItem(id) {
		if (!state.ai || !id) return null;
		const pools = id.indexOf('m') === 0 || id.indexOf('g:') === 0 ? [state.me] : [state.ai];
		for (let one = 0; one < pools.length; one++) {
			const match = pools[one];
			// A repeating job exists both as a recurring entry and as an item with the same id; the recurring entry
			// (schedule, switch) is the one used.
			const hit =
				match.recurring.find((rec) => rec.id === id) || match.items.find((x) => x.id === id);
			if (hit) return hit;
		}
		return null;
	}
	function pairHtml(label, value) {
		return `<div class="nv-kv"><span>${escapeHtml(label)}</span><span>${value}</span></div>`;
	}
	// Tags in the add form: chips for the chosen ones plus "+ Tags", which opens the same picker as the details
	// pane.
	function formTagList(file) {
		return [
			`<div class="nv-fld"><span>${escapeHtml(phrase('nv.k.project'))}</span>`,
			`${tagLine({ tags: file.tags || [] }, 'new')}</div>`,
		].join('');
	}
	const DURATION_CHOICES = [15, 30, 45, 60, 90, 120, 180, 240];
	const REMINDER_CHOICES = ['0', '5', '15', '30', '60'];
	const LEVEL_LABELS = { suggest: 'nv.lp.m_suggest', auto: 'nv.lp.m_auto', full: 'nv.lp.m_full' };
	const LEVEL_NOTES = {
		suggest: 'cs.si_level_note_suggest',
		auto: 'cs.si_level_note_auto',
		full: 'cs.si_level_note_full',
	};
	function toMinutes(hm) {
		const pr = String(hm || '0:0').split(':');
		return Number(pr[0]) * 60 + Number(pr[1] || 0);
	}
	function fromMinutes(match) {
		match = Math.max(0, Math.min(23 * 60 + 59, match));
		return `${twoDigits(Math.floor(match / 60))}:${twoDigits(match % 60)}`;
	}
	function durationText(match) {
		return match >= 60
			? phrase('nv.ap.h', { h: Math.floor(match / 60) }) +
					(match % 60 ? ` ${phrase('nv.ap.m', { m: match % 60 })}` : '')
			: phrase('nv.ap.m', { m: match });
	}
	function durationSelect(current, attr) {
		const bucket =
			DURATION_CHOICES.indexOf(current) >= 0
				? DURATION_CHOICES
				: DURATION_CHOICES.concat([current]).sort((a, b) => a - b);
		return [
			`<select class="nv-psel" ${attr} aria-label="${escapeHtml(phrase('nv.ap.dur'))}">`,
			`${bucket.map((match) => `<option value="${match}"${match === current ? ' selected' : ''}>${escapeHtml(durationText(match))}</option>`).join('')}</select>`,
		].join('');
	}
	function reminderSelect(current, attr) {
		return [
			`<select class="nv-psel" ${attr} aria-label="${escapeHtml(phrase('nv.ap.remind'))}">`,
			`${REMINDER_CHOICES.map((v) => `<option value="${v}"${String(current || '15') === v ? ' selected' : ''}>${escapeHtml(v === '0' ? phrase('nv.ap.no_remind') : phrase('nv.ap.before', { n: v }))}</option>`).join('')}</select>`,
		].join('');
	}
	function appointmentDetail(entry, phone) {
		const todo = entry.raw,
			dur = Math.max(5, toMinutes(todo.end) - toMinutes(todo.time));
		let markup = [
			`<div class="nv-dhead nv-mhead"><i class="nv-abar big" style="background:`,
			`${escapeHtml(appointmentColor(entry))}"></i>`,
			`<textarea class="nv-titleed" data-mtitle="${escapeHtml(todo.id)}`,
			`" rows="1" aria-label="${escapeHtml(phrase('nv.ap.what'))}">`,
			`${escapeHtml(todo.title)}</textarea></div>`,
			`${appointmentChip(entry) ? `<div>${appointmentChip(entry)}</div>` : ''}`,
			`${tagLine(todo, todo.id)}`,
		].join('');
		markup += [
			`<div class="nv-sec2">`,
			`<button type="button" class="nv-kv nv-kvb" data-act="pick-date" data-id="`,
			`${escapeHtml(entry.id)}"><span>${iconSvg('clock')}`,
			`${escapeHtml(phrase('nv.ap.start'))}</span><span>`,
			`${escapeHtml(whenLabelFor(entry.date, todo.time))}</span></button>`,
			`<label class="nv-kv"><span>${iconSvg('hourglass')}${escapeHtml(phrase('nv.ap.dur'))}`,
			`</span>${durationSelect(dur, `data-adur="${escapeHtml(todo.id)}"`)}</label>`,
			`${pairHtml(phrase('nv.ap.end'), escapeHtml(todo.end || ''))}<label class="nv-kv">`,
			`<span>${iconSvg('bell')}${escapeHtml(phrase('nv.ap.remind'))}</span>`,
			`${reminderSelect(todo.remind, `data-arem="${escapeHtml(todo.id)}"`)}</label>`,
			`<label class="nv-kv"><span>${iconSvg('map-pin')}${escapeHtml(phrase('nv.ap.where'))}`,
			`</span><input class="nv-psel" data-aloc="${escapeHtml(todo.id)}" value="`,
			`${escapeHtml(todo.location || '')}" placeholder="`,
			`${escapeHtml(phrase('nv.ap.where_ph'))}"></label>`,
			`<button type="button" class="nv-kv nv-kvb" data-act="pick-rep" data-id="`,
			`${escapeHtml(entry.id)}"><span>${iconSvg('repeat')}`,
			`${escapeHtml(phrase('nv.k.repeat'))}</span><span>`,
			`${escapeHtml(todo.repeat ? describeRepeat(todo.repeat) : phrase('nv.f.rep_none'))}`,
			`</span></button></div>`,
		].join('');
		if (todo.prep)
			markup += [
				`<div class="nv-sec2"><div class="nv-from">${avatarHtml(CORE_SLUG, 16)}`,
				`${escapeHtml(phrase('nv.ap.prep_set'))}</div><div class="nv-res">`,
				`${escapeHtml(todo.prep)}</div></div>`,
			].join('');
		markup += [
			`<div class="nv-sec2"><textarea class="nv-ta" data-mnotes="${escapeHtml(todo.id)}`,
			`" placeholder="${escapeHtml(phrase('nv.notes_ph'))}" aria-label="`,
			`${escapeHtml(phrase('nv.notes_ph'))}">${escapeHtml(todo.notes || '')}</textarea>`,
			`${noteLinksHtml(todo)}</div>`,
		].join('');
		if (!phone)
			markup += `<div class="nv-sec2"><div class="nv-acts">${menuButtonsHtml(entry)}</div></div>`;
		return markup;
	}
	function ownerTaskDetail(entry, phone) {
		if (entry.appt) return appointmentDetail(entry, phone);
		const todo = entry.raw,
			rep = !!todo.repeat,
			occ = entry.occ || null,
			done = entry.sc ? entry.doneToday : entry.st === 'done';
		let markup = [
			`<div class="nv-dhead nv-mhead">`,
			`${isHabit(todo) ? habitCheck(todo, 'big') : entry.sc ? (done ? `<span class="nv-ck on big" data-act="uncheck" data-id="${escapeHtml(entry.id)}" role="checkbox" aria-checked="true" tabindex="0" aria-label="${escapeHtml(phrase('nv.a.uncheck'))}">${iconSvg('check')}</span>` : `<span class="nv-ck big" data-act="check" data-id="${escapeHtml(entry.id)}" role="checkbox" aria-checked="false" tabindex="0" aria-label="${escapeHtml(phrase('nv.a.check', { t: entry.title }))}"></span>`) : checkHtml(entry).replace('class="nv-ck', 'class="nv-ck big')}`,
			`<textarea class="nv-titleed" data-mtitle="${escapeHtml(todo.id)}`,
			`" rows="1" aria-label="${escapeHtml(phrase('nv.f.what'))}">${escapeHtml(todo.title)}`,
			`</textarea></div>${tagLine(todo, todo.id)}`,
		].join('');
		if (todo.from_naota)
			markup += `<div class="nv-from">${avatarHtml(CORE_SLUG, 16)}${escapeHtml(phrase('nv.from_naota_long'))}</div>`;
		markup += [
			`<div class="nv-sec2">`,
			`<button type="button" class="nv-kv nv-kvb" data-act="pick-date" data-id="`,
			`${escapeHtml(entry.id)}"><span>${iconSvg('clock')}${escapeHtml(phrase('nv.k.when'))}`,
			`</span><span>${escapeHtml(whenLabelFor(occ && rep ? occ : todo.date, todo.time))}`,
			`</span></button>`,
			`<button type="button" class="nv-kv nv-kvb" data-act="pick-rep" data-id="`,
			`${escapeHtml(entry.id)}"><span>${iconSvg('repeat')}`,
			`${escapeHtml(phrase('nv.k.repeat'))}</span><span>`,
			`${escapeHtml(rep ? describeRepeat(todo.repeat) : phrase('nv.f.rep_none'))}</span>`,
			`</button>`,
			`${rep && todo.kind !== 'appt' ? `<div class="nv-kv"><span>${iconSvg('flame', 'c-habit')}${escapeHtml(phrase('nv.h.is_habit'))}</span><button type="button" class="nv-sw" role="switch" aria-checked="${isHabit(todo)}" aria-label="${escapeHtml(phrase('nv.h.is_habit'))}" data-act="htog" data-id="m:${escapeHtml(todo.id)}"><span></span></button></div>` : ''}</div>`,
		].join('');
		const acts = [
			`${done ? '' : `<button type="button" class="nv-btn pri" data-act="check" data-id="${escapeHtml(entry.id)}">${iconSvg('check')}${escapeHtml(phrase('nv.a.done'))}</button>`}`,
			`<button type="button" class="nv-btn" data-act="tonaota" data-id="`,
			`${escapeHtml(entry.id)}">${avatarHtml(CORE_SLUG, 16)}`,
			`${escapeHtml(phrase('nv.a.tonaota'))}</button>`,
		].join('');
		markup += subtasksHtml(todo);
		markup += `<div class="nv-sec2"><div class="nv-acts">${acts}</div></div>`;
		markup += [
			`<div class="nv-sec2"><textarea class="nv-ta" data-mnotes="${escapeHtml(todo.id)}`,
			`" placeholder="${escapeHtml(phrase('nv.notes_ph'))}" aria-label="`,
			`${escapeHtml(phrase('nv.notes_ph'))}">${escapeHtml(todo.notes || '')}</textarea>`,
			`${noteLinksHtml(todo)}</div>`,
		].join('');
		if (isHabit(todo)) markup += `<div class="nv-sec2">${streakPanel(todo)}</div>`;
		if (!phone)
			markup += `<div class="nv-sec2"><div class="nv-acts">${menuButtonsHtml(entry)}</div></div>`;
		return markup;
	}
	// A Google Calendar event, shown read only; it is edited in Google.
	function calendarDetail(entry, phone) {
		const todo = entry.raw;
		let markup = [
			`<div class="nv-dhead nv-mhead"><i class="nv-abar big" style="background:`,
			`${escapeHtml(appointmentColor(entry))}"></i><h3>${escapeHtml(entry.title)}</h3>`,
			`</div>${appointmentChip(entry) ? `<div>${appointmentChip(entry)}</div>` : ''}`,
			`<div class="nv-sec2">`,
			`${pairHtml(phrase('nv.ap.start'), escapeHtml(todo.all_day ? `${dayTitle(entry.date)}, ${phrase('nv.g.allday')}` : whenLabelFor(entry.date, entry.time)))}`,
			`${entry.end ? pairHtml(phrase('nv.ap.end'), escapeHtml(entry.end)) : ''}`,
			`${todo.location ? pairHtml(phrase('nv.ap.where'), escapeHtml(todo.location)) : ''}`,
			`${pairHtml(phrase('nv.g.from'), escapeHtml(todo.source || phrase('nv.g.src')))}`,
			`</div><div class="nv-sec2"><div class="nv-from">${iconSvg('lock')}`,
			`${escapeHtml(phrase('nv.g.readonly'))}</div></div>`,
		].join('');
		if (!phone && todo.link)
			markup += `<div class="nv-sec2"><div class="nv-acts">${menuButtonsHtml(entry)}</div></div>`;
		return markup;
	}
	function detailPaneHtml(entry, phone) {
		if (entry.src === 'gcal') return calendarDetail(entry, phone);
		if (entry.src === 'mine') return ownerTaskDetail(entry, phone);
		const isRep = !!entry.sc;
		const rec = isRep ? entry : state.ai.recurring.find((x) => x.id === entry.id);
		const dchip = isRep
			? ''
			: chipHtml(entry) +
				(entry.unverified && entry.st !== 'done'
					? `<span class="nv-chip s-ask">${escapeHtml(phrase('nv.st.unverified'))}</span>`
					: '');
		let markup = [
			`<div class="nv-dhead">${dchip}<h3>${escapeHtml(entry.title)}</h3>`,
			`${entry.desc && entry.desc !== entry.title ? `<div class="nv-desc">${escapeHtml(entry.desc)}</div>` : ''}</div>`,
		].join('');
		let acts = '';
		if (isRep) {
			acts = entry.running
				? [
						`<button type="button" class="nv-btn" data-act="rstop" data-id="`,
						`${escapeHtml(entry.id)}">${iconSvg('square')}${escapeHtml(phrase('nv.a.stop'))}</button>`,
					].join('')
				: [
						`<button type="button" class="nv-btn pri" data-act="rrun" data-id="`,
						`${escapeHtml(entry.id)}"${entry.on ? '' : ' disabled'}>${iconSvg('play')}`,
						`${escapeHtml(phrase('nv.a.run'))}</button>`,
					].join('');
		} else if (entry.st === 'run')
			acts = [
				`<button type="button" class="nv-btn" data-act="stop" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('square')}${escapeHtml(phrase('nv.a.stop'))}</button>`,
			].join('');
		else if (entry.src === 'kanban' && entry.st === 'ask' && entry.blockKind === 'capability')
			acts = [
				`<button type="button" class="nv-btn pri" data-act="grant" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('key-round')}${escapeHtml(phrase('nv.a.grant'))}</button>`,
			].join('');
		// The acceptance check rejected the result. There is nothing to reply to, so offer two choices instead of a
		// reply box.
		else if (
			entry.src === 'kanban' &&
			entry.st === 'ask' &&
			entry.blockKind === 'acceptance_failed'
		)
			acts = [
				`<button type="button" class="nv-btn pri" data-act="accfix" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('rotate-cw')}${escapeHtml(phrase('nv.a.accfix'))}`,
				`</button><button type="button" class="nv-btn" data-act="accok" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('check')}${escapeHtml(phrase('nv.a.accok'))}</button>`,
			].join('');
		else if (entry.src === 'kanban' && entry.st === 'ask' && entry.status === 'review')
			acts = [
				`<button type="button" class="nv-btn pri" data-act="approve" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('check')}${escapeHtml(phrase('nv.a.approve'))}</button>`,
			].join('');
		else if (!CLOSED[entry.st] && entry.st !== 'ask')
			acts = [
				`<button type="button" class="nv-btn pri" data-act="run" data-id="`,
				`${escapeHtml(entry.id)}">${iconSvg('play')}`,
				`${escapeHtml(entry.st === 'calm' ? phrase('nv.a.retry') : phrase('nv.a.run'))}</button>`,
			].join('');
		const prog = isRep
			? entry.on
				? phrase('nv.rep.next', { t: entry.next ? whenLabel(entry.next) : '-' })
				: phrase('nv.rep.off')
			: entry.st === 'done'
				? entry.result || phrase('nv.log.empty')
				: entry.st === 'ask'
					? entry.reason || phrase('nv.st.ask')
					: entry.st === 'calm'
						? entry.reason || phrase('nv.st.calm')
						: entry.st === 'run'
							? phrase('nv.st.run')
							: entry.st === 'cancel'
								? phrase('nv.st.cancel')
								: entry.st === 'queue'
									? phrase('nv.prog.queue')
									: phrase('nv.prog.sched');
		const warn = entry.unverified
			? `<div class="nv-note c-ask">${escapeHtml(phrase('nv.acc.unverified'))}</div>`
			: '';
		markup += [
			`<div class="nv-sec2"><div class="nv-cap">`,
			`${escapeHtml(entry.st === 'done' ? phrase('nv.cap.result') : entry.blockKind === 'acceptance_failed' && entry.st === 'ask' ? phrase('nv.acc.cap') : phrase('nv.cap.progress'))}`,
			`</div>${warn}<div class="nv-res">${escapeHtml(prog)}</div>`,
			`${acts ? `<div class="nv-acts">${acts}</div>` : ''}</div>`,
		].join('');
		// Steps only the owner can take (listen, approve, upload a file larger than a tool allows), which the
		// specifier or checker set aside instead of failing the whole job.
		const left =
			!isRep && entry.src === 'kanban' ? ((entry.raw && entry.raw.metadata) || {}).handoff : null;
		if (left && left.length) {
			markup += [
				`<div class="nv-sec2"><div class="nv-cap">${escapeHtml(phrase('nv.handoff.cap'))}`,
				`</div><ul class="nv-left">${left.map((x) => `<li>${escapeHtml(x)}</li>`).join('')}</ul></div>`,
			].join('');
		}
		if (
			!isRep &&
			entry.src === 'kanban' &&
			entry.st === 'ask' &&
			entry.blockKind === 'needs_input'
		) {
			markup += [
				`<form class="nv-sec2 nv-answer" data-answer="${escapeHtml(entry.id)}">`,
				`<label class="nv-cap" for="nvAns">${escapeHtml(phrase('nv.answer'))}</label>`,
				`<textarea id="nvAns" class="nv-ta" required></textarea><div class="nv-acts">`,
				`<button type="submit" class="nv-btn pri">${escapeHtml(phrase('nv.send'))}</button></div></form>`,
			].join('');
		}
		let info = '';
		if (!isRep && entry.date)
			info += pairHtml(
				phrase('nv.k.when'),
				escapeHtml(dayTitle(entry.date) + (entry.time ? `, ${entry.time}` : '')),
			);
		if (rec) info += pairHtml(phrase('nv.k.repeat'), escapeHtml(rec.sc));
		info += pairHtml(
			phrase('nv.k.who'),
			`<span class="nv-who">${avatarHtml(entry.who, 16)}${escapeHtml(assistantName(entry.who))}</span>`,
		);
		info += pairHtml(
			phrase('nv.k.how'),
			escapeHtml(entry.mode === 'remind' ? phrase('nv.mode.remind') : phrase('nv.mode.do')),
		);
		// The permission level of a reminder or loop, as the old Scheduled cards displayed it.
		const lvl =
			entry.src === 'loop'
				? (entry.raw || {}).mode
				: entry.src === 'reminder' && entry.mode !== 'remind'
					? (entry.raw || {}).muc_quyen || 'full'
					: '';
		if (lvl)
			info += pairHtml(
				phrase('nv.lp.mode'),
				[
					`<span class="nv-lvl${lvl === 'full' ? ' full' : ''}">`,
					`${escapeHtml(phrase(LEVEL_LABELS[lvl] || LEVEL_LABELS.full))}</span>`,
				].join(''),
			);
		info += pairHtml(
			phrase('nv.k.kind'),
			escapeHtml(
				phrase(
					{
						kanban: 'nv.src.kanban',
						reminder: 'nv.src.reminder',
						loop: 'nv.src.loop',
						watch: 'nv.src.watch',
					}[entry.src] || 'nv.src.kanban',
				),
			),
		);
		if (rec)
			info += [
				`<div class="nv-kv"><span>${escapeHtml(phrase('nv.k.on'))}</span>`,
				`<button type="button" class="nv-sw" role="switch" aria-checked="${rec.on}`,
				`" aria-label="${escapeHtml(phrase('nv.k.on'))}" data-act="rtog" data-id="`,
				`${escapeHtml(rec.id)}"><span></span></button></div>`,
			].join('');
		markup += `<div class="nv-sec2">${info}</div>`;
		if (entry.st === 'done' && entry.src === 'kanban') {
			markup += [
				`<form class="nv-sec2 nv-answer" data-follow="${escapeHtml(entry.id)}">`,
				`<label class="nv-cap" for="nvFu">${escapeHtml(phrase('nv.follow'))}</label>`,
				`<textarea id="nvFu" class="nv-ta" placeholder="${escapeHtml(phrase('nv.follow_ph'))}`,
				`" required></textarea><div class="nv-acts"><button type="submit" class="nv-btn pri">`,
				`${escapeHtml(phrase('nv.send'))}</button></div></form>`,
			].join('');
		}
		if (!phone)
			markup += `<div class="nv-sec2"><div class="nv-acts">${menuButtonsHtml(entry)}</div></div>`;
		return markup;
	}
	function drawerPaneHtml(entry) {
		return [
			`<div class="nv-scrim" data-act="close"></div>`,
			`<aside class="nv-drawer" role="dialog" aria-modal="true" aria-label="`,
			`${escapeHtml(phrase('nv.detail'))}"><div class="nv-dh"><span>`,
			`${entry.src === 'mine' || entry.src === 'gcal' ? iconSvg('circle-user') + escapeHtml(phrase('nv.tab.me')) : escapeHtml(phrase('nv.detail'))}`,
			`</span><button type="button" class="nv-x" data-act="close" aria-label="`,
			`${escapeHtml(phrase('nv.close'))}">${iconSvg('x')}</button></div>`,
			`${detailPaneHtml(entry)}</aside>`,
		].join('');
	}

	// The "..." menu.
	function menuEntries(entry) {
		const isRep = !!entry.sc,
			sources = entry.src,
			out = [];
		if (sources === 'gcal')
			return entry.raw && entry.raw.link ? [['gopen', 'external-link', 'nv.g.open']] : [];
		if (sources === 'mine') {
			if (entry.id.indexOf('mo:') === 0 || entry.id.indexOf('md:') === 0)
				return [['open', 'pencil', 'nv.a.edit']];
			out.push(['edit', 'pencil', 'nv.a.edit']);
			if (!entry.appt) out.push(['tonaota', 'bot', 'nv.a.tonaota']);
			if ((state.brains || []).length > 1) {
				out.push(['move', 'arrow-right-left', 'nv.a.move']);
				out.push(['copy', 'copy', 'nv.a.copy']);
			}
			out.push(['del', 'trash-2', 'nv.a.del']);
			return out;
		}
		if ((sources === 'reminder' && (isRep || !CLOSED[entry.st])) || sources === 'loop')
			out.push(['edit', 'pencil', 'nv.a.edit']);
		if (isRep && sources === 'reminder') out.push(['skip', 'skip-forward', 'nv.a.skip']);
		if (isRep)
			out.push(['rtog', entry.on ? 'pause' : 'play', entry.on ? 'nv.a.pause' : 'nv.a.resume']);
		if (!isRep && (sources === 'kanban' || sources === 'reminder') && !CLOSED[entry.st])
			out.push(['cancel', 'circle-x', 'nv.a.cancel']);
		if ((sources === 'kanban' || sources === 'reminder') && !CLOSED[entry.st] && entry.st !== 'run')
			out.push(['tome', 'circle-user', 'nv.a.tome']);
		if (
			(sources === 'reminder' || sources === 'loop') &&
			!CLOSED[entry.st] &&
			(state.brains || []).length > 1
		)
			out.push(['move', 'arrow-right-left', 'nv.a.move']);
		out.push(['del', 'trash-2', 'nv.a.del']);
		return out;
	}
	function menuButtonsHtml(entry) {
		// The owner's task drawer already shows "Give to Naota" beside Done.
		return menuEntries(entry)
			.filter((match) => !(entry.src === 'mine' && match[0] === 'tonaota'))
			.map((match) =>
				[
					`<button type="button" class="nv-btn sm${match[0] === 'del' ? ' ghost danger' : ''}`,
					`" data-act="m-${match[0]}" data-id="${escapeHtml(entry.id)}">${iconSvg(match[1])}`,
					`${escapeHtml(phrase(match[2]))}</button>`,
				].join(''),
			)
			.join('');
	}

	// Sheets: menu, brains, project, date picker, repeat picker.
	function sheetShell(title, body) {
		return [
			`<div class="nv-sheet-scrim" data-act="sheetclose"></div>`,
			`<div class="nv-sheet" role="dialog" aria-modal="true" aria-label="`,
			`${escapeHtml(title)}"><div class="nv-sheet-h"><b>${escapeHtml(title)}</b>`,
			`<button type="button" class="nv-x" data-act="sheetclose" aria-label="`,
			`${escapeHtml(phrase('nv.close'))}">${iconSvg('x')}</button></div>${body}</div>`,
		].join('');
	}
	function sheetBodyHtml() {
		const sheet = state.sheet;
		if (!sheet) return '';
		if (sheet.kind === 'date') return sheetShell(phrase('nv.k.when'), datePanelHtml(sheet));
		if (sheet.kind === 'rep') return sheetShell(phrase('nv.k.repeat'), repeatPanelHtml(sheet));
		if (sheet.kind === 'project')
			return sheetShell(
				sheet.id ? phrase('nv.p.edit') : phrase('nv.p.new'),
				projectPickerHtml(sheet),
			);
		if (sheet.kind === 'pmenu') {
			const pr = projectById(sheet.id);
			if (!pr) return '';
			const nb = tagSiblings(pr.id);
			return sheetShell(
				pr.name,
				[
					`<div class="nv-sheet-b">`,
					`<button type="button" class="nv-mi" data-act="pedit" data-id="${escapeHtml(pr.id)}">`,
					`${iconSvg('pencil')}${escapeHtml(phrase('nv.p.edit'))}</button>`,
					`${nb.up ? `<button type="button" class="nv-mi" data-act="pmove" data-id="${escapeHtml(pr.id)}" data-v="-1">${iconSvg('arrow-up')}${escapeHtml(phrase('nv.t.up'))}</button>` : ''}`,
					`${nb.down ? `<button type="button" class="nv-mi" data-act="pmove" data-id="${escapeHtml(pr.id)}" data-v="1">${iconSvg('arrow-down')}${escapeHtml(phrase('nv.t.down'))}</button>` : ''}`,
					`<button type="button" class="nv-mi danger" data-act="pdel" data-id="`,
					`${escapeHtml(pr.id)}">${iconSvg('trash-2')}${escapeHtml(phrase('nv.p.del'))}</button></div>`,
				].join(''),
			);
		}
		if (sheet.kind === 'tags') {
			const current =
					sheet.id === 'new' ? state.form.tags || [] : tagList(ownerTask(sheet.id) || {}),
				P = projectEntries().list;
			return sheetShell(
				phrase('nv.t.pick'),
				[
					`<div class="nv-sheet-b">`,
					`${
						P.length
							? P.map((x) => {
									const on = current.indexOf(x.id) >= 0;
									return `<button type="button" class="nv-mi nv-tagmi" data-act="tagtog" data-id="${escapeHtml(sheet.id)}" data-v="${escapeHtml(x.id)}" role="checkbox" aria-checked="${on}">${x.mark}<span class="nv-lbl">${escapeHtml(x.name)}</span>${on ? iconSvg('check', 'c-ok') : ''}</button>`;
								}).join('')
							: `<div class="nv-empty">${escapeHtml(phrase('nv.t.none'))}</div>`
					}`,
					`<form class="nv-subadd nv-tagnew" data-tagnew="${escapeHtml(sheet.id)}">`,
					`${iconSvg('plus')}<input placeholder="${escapeHtml(phrase('nv.t.new_ph'))}`,
					`" aria-label="${escapeHtml(phrase('nv.t.new_ph'))}" enterkeyhint="done"></form></div>`,
				].join(''),
			);
		}
		if (sheet.kind === 'clean') return sheetShell(phrase('nv.pu.cs_title'), cleanDaySheet());
		if (sheet.kind === 'morning') return sheetShell(phrase('nv.pu.m_title'), morningSheetHtml());
		if (sheet.kind === 'cel') return cheerHtml(sheet);
		if (sheet.kind === 'stuck') return stuckSheetHtml(sheet);
		if (sheet.kind === 'note') {
			return sheetShell(
				phrase('nv.ln.title'),
				[
					`<div class="nv-sheet-b"><div class="nv-search nv-nlq">${iconSvg('search')}`,
					`<input type="search" data-nlq="${escapeHtml(sheet.id)}`,
					`" autocomplete="off" placeholder="${escapeHtml(phrase('nv.ln.ph'))}" aria-label="`,
					`${escapeHtml(phrase('nv.ln.ph'))}" value="${escapeHtml(sheet.q || '')}"></div>`,
					`<div class="nv-nlres">${noteHits(sheet)}</div></div>`,
				].join(''),
			);
		}
		const entry = findItem(sheet.id);
		if (!entry) return '';
		if (sheet.kind === 'move' || sheet.kind === 'copy') {
			const others = (state.brains || []).filter(
				(b) => b.path !== activeBrain() && !(activeBrain() === 'brain' && b.def),
			);
			return sheetShell(
				entry.title,
				[
					`<div class="nv-sheet-b">`,
					`${others.map((b) => `<button type="button" class="nv-mi" data-act="${sheet.kind}-to" data-id="${escapeHtml(entry.id)}" data-v="${escapeHtml(b.path)}">${iconSvg('brain')}${escapeHtml(b.name)}</button>`).join('')}</div>`,
				].join(''),
			);
		}
		return sheetShell(
			entry.title,
			[
				`<div class="nv-sheet-b">`,
				`${menuEntries(entry)
					.map(
						(match) =>
							`<button type="button" class="nv-mi${match[0] === 'del' ? ' danger' : ''}" data-act="m-${match[0]}" data-id="${escapeHtml(entry.id)}">${iconSvg(match[1])}${escapeHtml(phrase(match[2]))}</button>`,
					)
					.join('')}</div>`,
			].join(''),
		);
	}
	// A new tag gets the first colour not yet used (blue first, the former default) and then cycles.
	function unusedColor() {
		const used = ((state.my && state.my.projects) || []).map((pr) =>
			String(pr.color).toLowerCase(),
		);
		const order = PALETTE.slice(5).concat(PALETTE.slice(0, 5));
		return order.find((ch) => used.indexOf(ch) < 0) || order[used.length % order.length];
	}
	function ownerTask(id) {
		return ((state.my && state.my.tasks) || []).find((x) => x.id === id) || null;
	}
	// Moving up or down stays inside the tag's group, so pinned tags remain above the rest.
	function tagSiblings(id) {
		const bucket = projectEntries().list,
			one = bucket.findIndex((x) => x.id === id);
		return {
			L: bucket,
			i: one,
			up: one > 0 && bucket[one - 1].pin === bucket[one].pin,
			down: one >= 0 && one < bucket.length - 1 && bucket[one + 1].pin === bucket[one].pin,
		};
	}
	function sortTags(ids) {
		return runAction(
			ownerCall({ __url: '/my-tasks/project', order_ids: ids }),
			phrase('nv.t.moved'),
		);
	}
	function noteHits(sheet) {
		if (!sheet.q) return '';
		if (!sheet.res)
			return `<div class="nv-empty pg-loading">${escapeHtml(phrase('common.loading'))}</div>`;
		if (!sheet.res.length) return `<div class="nv-empty">${escapeHtml(phrase('nv.ln.none'))}</div>`;
		return sheet.res
			.map((rec) =>
				[
					`<button type="button" class="nv-mi" data-act="nlpick" data-id="`,
					`${escapeHtml(sheet.id)}" data-v="${escapeHtml(rec.target)}">${iconSvg('file-text')}`,
					`<span class="nv-lbl">${escapeHtml(rec.name)}<small class="nv-nlp">`,
					`${escapeHtml(rec.path)}</small></span></button>`,
				].join(''),
			)
			.join('');
	}
	const NOTE_FILE_RE =
		/\.(md|markdown|txt|pdf|html?|csv|docx?|xlsx?|pptx?|png|jpe?g|gif|webp|svg)$/i;
	// Notes are linked by name ([[Note]], as chat and the editor resolve them); every other file by its path.
	async function findNotes(id, searchText) {
		const enc = encodeURIComponent(activeBrain()),
			h0 = await brainRoot();
		const rec = await fetchJson(
			`/files/search?brain=${enc}&q=${encodeURIComponent(searchText)}&limit=40`,
		);
		if (!state || !state.sheet || state.sheet.kind !== 'note' || state.sheet.q !== searchText)
			return;
		const home = h0 ? `${h0}/` : '';
		// Keep only what a person would open to read (notes, documents, images), not the app's data files.
		state.sheet.res = ((rec && rec.items) || [])
			.filter((x) => x && x.type !== 'dir' && x.path && NOTE_FILE_RE.test(x.name || x.path))
			.map((x) => {
				let path = String(x.path).replace(/\\/g, '/');
				if (home && path.indexOf(home) === 0) path = path.slice(home.length);
				const name = x.name || path.split('/').pop(),
					md = /\.md$/i.test(name);
				return {
					name: md ? name.replace(/\.md$/i, '') : name,
					path: path,
					target: md ? name.replace(/\.md$/i, '') : path,
				};
			})
			.slice(0, 20);
		const box = state.root.querySelector('.nv-nlres');
		if (box) box.innerHTML = noteHits(state.sheet);
	}
	function projectPickerHtml(sheet) {
		return [
			`<form class="nv-pform" data-pform="1">`,
			`<input class="nv-inp" id="nvPName" required placeholder="`,
			`${escapeHtml(phrase('nv.p.name_ph'))}" value="${escapeHtml(sheet.name || '')}`,
			`" aria-label="${escapeHtml(phrase('nv.p.name_ph'))}">`,
			`<div class="nv-colors" role="radiogroup" aria-label="`,
			`${escapeHtml(phrase('nv.p.color'))}">`,
			`${PALETTE.map((ch) => `<button type="button" role="radio" class="nv-color${sheet.color === ch ? ' on' : ''}" style="background:${ch}" data-act="pcol" data-v="${ch}" aria-checked="${sheet.color === ch}" aria-label="${ch}"></button>`).join('')}`,
			`</div><div class="nv-acts end">`,
			`<button type="button" class="nv-btn ghost" data-act="sheetclose">`,
			`${escapeHtml(phrase('nv.cancel'))}</button><button type="submit" class="nv-btn pri">`,
			`${escapeHtml(phrase('nv.save'))}</button></div></form>`,
		].join('');
	}
	// Date picker: quick picks as icons (no date first), a month starting on Monday, times every 30 minutes and
	// "other time".
	function datePanelHtml(sheet) {
		const dayVal = sheet.d,
			todo = todayIso(),
			mon = (() => {
				const x = new Date(`${todo}T12:00:00`);
				const prop = (8 - x.getDay()) % 7 || 7;
				return shiftDays(todo, prop);
			})();
		const quick = [
			['', 'inbox', 'nv.dp.none'],
			[todo, 'sun', 'nv.d.today'],
			[shiftDays(todo, 1), 'sunrise', 'nv.d.tom'],
			[mon, 'calendar', 'nv.dp.monday'],
		];
		let markup = [
			`<div class="nv-dpq">`,
			`${quick.map((x) => `<button type="button" class="nv-dpb${(dayVal.date || '') === x[0] ? ' on' : ''}" data-act="dp-set" data-v="${x[0]}" aria-label="${escapeHtml(phrase(x[2]))}" title="${escapeHtml(phrase(x[2]))}">${iconSvg(x[1])}</button>`).join('')}</div>`,
		].join('');
		const vm = dayVal.vm,
			first = new Date(`${vm}-01T12:00:00`),
			lead = (first.getDay() + 6) % 7,
			nd = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
		markup += [
			`<div class="nv-dpm">`,
			`<button type="button" class="nv-x" data-act="dp-mon" data-v="-1" aria-label="`,
			`${escapeHtml(phrase('nv.dp.prev'))}">${iconSvg('chevron-left')}</button><b>`,
			`${escapeHtml(first.toLocaleDateString(uiLocale(), { month: 'long', year: 'numeric' }))}`,
			`</b><button type="button" class="nv-x" data-act="dp-mon" data-v="1" aria-label="`,
			`${escapeHtml(phrase('nv.dp.next'))}">${iconSvg('chevron-right')}</button></div>`,
		].join('');
		markup += [
			`<div class="nv-dpg">`,
			`${[1, 2, 3, 4, 5, 6, 0].map((prop) => `<span class="nv-dpw">${escapeHtml(phrase(WEEKDAY_KEYS[prop]))}</span>`).join('')}`,
		].join('');
		for (let one = 0; one < lead; one++) markup += '<span></span>';
		for (let count = 1; count <= nd; count++) {
			const dayIso = `${vm}-${twoDigits(count)}`;
			markup += [
				`<button type="button" class="nv-dpd${dayIso === dayVal.date ? ' on' : ''}`,
				`${dayIso === todo ? ' tdy' : ''}${dayIso < todo ? ' past' : ''}`,
				`" data-act="dp-set" data-v="${dayIso}">${count}</button>`,
			].join('');
		}
		markup += '</div>';
		let times = `<option value="">${escapeHtml(phrase('nv.f.no_time'))}</option>`;
		for (let prop = 0; prop < 48; prop++) {
			const heading = `${twoDigits(Math.floor(prop / 2))}:${prop % 2 ? '30' : '00'}`;
			times += `<option${heading === dayVal.time ? ' selected' : ''}>${heading}</option>`;
		}
		if (dayVal.time && !/:(00|30)$/.test(dayVal.time))
			times += `<option selected>${escapeHtml(dayVal.time)}</option>`;
		markup += [
			`<div class="nv-dpt"><label>${iconSvg('clock')}<select class="nv-inp" data-dp="time"`,
			`${dayVal.date ? '' : ' disabled'}>${times}</select></label>`,
			`<input type="time" class="nv-inp" data-dp="other" aria-label="`,
			`${escapeHtml(phrase('nv.dp.other'))}" title="${escapeHtml(phrase('nv.dp.other'))}"`,
			`${dayVal.date ? '' : ' disabled'}></div>`,
		].join('');
		return [
			`${markup}<div class="nv-acts two">`,
			`<button type="button" class="nv-btn ghost" data-act="dp-clear">`,
			`${escapeHtml(phrase('nv.dp.clear'))}</button>`,
			`<button type="button" class="nv-btn pri" data-act="dp-ok">`,
			`${escapeHtml(phrase('nv.dp.ok'))}</button></div>`,
		].join('');
	}
	// Repeat picker: "Every [n] [unit]", plus weekday circles for weekly repeats. Minutes and hours are offered
	// only for Naota jobs.
	function repeatPanelHtml(sheet) {
		const rec = sheet.r,
			units = sheet.naota
				? ['min', 'hour', 'day', 'week', 'month', 'year']
				: ['day', 'week', 'month', 'year'];
		let markup = [
			`<div class="nv-rp"><span>${escapeHtml(phrase('nv.rp.every'))}</span>`,
			`<input type="number" class="nv-inp nv-rpn" min="1" max="365" value="${rec.n || 1}`,
			`" data-rp="n" aria-label="${escapeHtml(phrase('nv.rp.n'))}">`,
			`<select class="nv-inp" data-rp="unit" aria-label="`,
			`${escapeHtml(phrase('nv.rp.unit'))}">`,
			`${units.map((u) => `<option value="${u}"${rec.unit === u ? ' selected' : ''}>${escapeHtml(phrase(REPEAT_KEYS[u]))}</option>`).join('')}</select></div>`,
		].join('');
		if (rec.unit === 'week') {
			markup += [
				`<div class="nv-wds">`,
				`${[1, 2, 3, 4, 5, 6, 0]
					.map((dayVal) => {
						const on = (rec.days || []).indexOf(dayVal) >= 0;
						return `<button type="button" class="nv-wd${on ? ' on' : ''}" data-act="rp-day" data-v="${dayVal}" aria-pressed="${on}">${escapeHtml(phrase(WEEKDAY_KEYS[dayVal]))}</button>`;
					})
					.join('')}</div>`,
			].join('');
		}
		return [
			`${markup}<div class="nv-acts two">`,
			`<button type="button" class="nv-btn ghost" data-act="rp-clear">`,
			`${escapeHtml(phrase('nv.rp.clear'))}</button>`,
			`<button type="button" class="nv-btn pri" data-act="rp-ok">`,
			`${escapeHtml(phrase('nv.dp.ok'))}</button></div>`,
		].join('');
	}

	// Habits: list header, mascot, checkbox, streak card. The mascot is Naota's own (dashboard/pet.js), the
	// rounded square of the NAOTA logo in its yellow, and it shows every feeling through its eyes alone, with
	// no mouth.
	const MASCOT_BODY =
			'M111 85 H209 Q235 85 235 111 V209 Q235 235 209 235 H111 Q85 235 85 209 V111 Q85 85 111 85 Z',
		MASCOT_FILL = '#fccb1d';
	const MASCOT_EYES = {
		neutral: '<ellipse rx="7.2" ry="17.5"/>',
		curious: '<ellipse cy="-2" rx="8.4" ry="21"/>',
		excited: '<ellipse cy="-1" rx="9.2" ry="22.5"/>',
		happy: '<path class="pl" d="M-9 6 Q0 -7 9 6"/>',
		sleepy: '<path class="pl" d="M-9 6 H9"/>',
		// both half-closed eyes at the same height; the earlier 5px offset looked lopsided.
		suspicious: '<path class="pl" d="M-9 -1 H9"/>',
		wink: ['<path class="pl" d="M-9 3 Q0 -7 9 3"/>', '<ellipse rx="7.2" ry="17.5"/>'],
		love: '<path d="M0 11 C-15 0 -13 -13 -5.5 -13 C-2 -13 0 -10 0 -7.5 C0 -10 2 -13 5.5 -13 C13 -13 15 0 0 11 Z"/>',
		gang: ['<path class="pl" d="M-8 -9 L6 0 L-8 9"/>', '<path class="pl" d="M8 -9 L-6 0 L8 9"/>'],
	};
	// Small, still version of Naota's mascot (the "Naota" choice in the add form shows it instead of an
	// avatar).
	function mascotMini() {
		return [
			`<svg class="nv-jmini" viewBox="56 50 208 200" aria-hidden="true"><path d="`,
			`${MASCOT_BODY}" fill="${MASCOT_FILL}"/><g fill="#201e1e">`,
			`<ellipse cx="145" cy="156" rx="9" ry="20"/>`,
			`<ellipse cx="175" cy="156" rx="9" ry="20"/></g></svg>`,
		].join('');
	}
	function mascotStar(mood) {
		const evt = MASCOT_EYES[mood] || MASCOT_EYES.neutral,
			bucket = typeof evt === 'string' ? evt : evt[0],
			R = typeof evt === 'string' ? evt : evt[1];
		// Eyes centred on the star, glancing 4px toward the speech bubble when open; line-shaped eyes stay centred.
		const flat = /sleepy|love/.test(mood),
			dx = flat || mood === 'suspicious' ? 0 : 4,
			dy = flat ? 6 : mood === 'suspicious' ? 1 : -4;
		return (
			'<svg class="nv-star m-' +
			mood +
			'" viewBox="56 50 208 200" aria-hidden="true"><path d="' +
			MASCOT_BODY +
			'" fill="' +
			MASCOT_FILL +
			'"/><g class="je"><g transform="translate(' +
			(145 + dx) +
			' ' +
			(160 + dy) +
			')">' +
			bucket +
			'</g><g transform="translate(' +
			(175 + dx) +
			' ' +
			(160 + dy) +
			')">' +
			R +
			'</g></g>' +
			// Sleepy mood: a small "z Z" floats up above the head.
			(mood === 'sleepy'
				? '<g class="zz"><text class="z1" x="206" y="100">z</text><text class="z2" x="226" y="72">Z</text></g>'
				: '') +
			'</svg>'
		);
	}
	var FLAME_SVG =
		'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5c.6 3.4 5.5 6 5.5 11.2A5.6 5.6 0 0 1 12 19.5a5.6 5.6 0 0 1-5.5-5.8c0-2.6 1.4-4.2 2.6-5.4.2 1.8 1 2.9 2.2 3.4C11 9 11 5.6 12 2.5z"/></svg>';
	// Habit checkbox: a ring normally, an icy dot while frozen, a dashed ring on a rest day and a flame once
	// done.
	function habitCheck(todo, className) {
		const prop = habitDay(todo, todayIso()),
			on = prop.doneToday,
			ice = !on && prop.frozen;
		if (prop.rest && !on)
			return [
				`<span class="nv-hck rest${className ? ` ${className}` : ''}${ice ? ' ice' : ''}`,
				`" data-act="hrest" data-id="m:${escapeHtml(todo.id)}" role="img" aria-label="`,
				`${escapeHtml(phrase('nv.h.rest_aria', { t: todo.title }))}" title="`,
				`${escapeHtml(phrase('nv.h.rest_t'))}"><i class="hx-ring${ice ? ' icy' : ''}"></i></span>`,
			].join('');
		const lit = on && state.lit && state.lit.id === todo.id ? state.lit : null;
		const fx = lit
			? `${lit.ice ? '<i class="hx-ring icy hx-melt"></i>' : ''}<i class="hx-wave"></i>`
			: '';
		return [
			`<span class="nv-hck${className ? ` ${className}` : ''}`,
			`${on ? ' on' : ice ? ' ice' : ''}${lit ? ` lit${lit.ice ? ' thaw' : ''}` : ''}`,
			`" data-act="${on ? 'uncheck' : 'check'}" data-id="m:${escapeHtml(todo.id)}`,
			`" role="checkbox" aria-checked="${on}" tabindex="0" aria-label="`,
			`${escapeHtml(on ? phrase('nv.a.uncheck') : phrase('nv.h.tick', { t: todo.title }))}`,
			`" title="`,
			`${escapeHtml(on ? phrase('nv.h.lit_t') : ice ? phrase('nv.h.ice_t') : phrase('nv.h.tick_t'))}`,
			`">${on ? FLAME_SVG : `<i class="hx-ring${ice ? ' icy' : ''}"></i>`}${fx}</span>`,
		].join('');
	}
	function streakBadge(todo) {
		const prop = habitDay(todo, todayIso());
		if (!prop || !prop.cur) return '';
		return [
			`<span class="nv-stkb`,
			`${prop.frozen ? ' ice' : prop.doneToday || prop.rest ? '' : ' dim'}">`,
			`${prop.frozen ? iconSvg('snowflake') : FLAME_SVG}${prop.cur}</span>`,
		].join('');
	}
	function habitHeader() {
		const status = habitSummary(state.my.tasks, todayIso());
		if (!status.H.length) return '';
		const activeModel = habitReport(status, todayIso(), state.my.coach),
			one = (state.hmsg || 0) % activeModel.length;
		const wkc = status.wk >= 80 ? 'ok' : status.wk >= 50 ? 'mid' : status.wk > 0 ? 'low' : 'off';
		const tile = (icon, className, v, lb) =>
			`<div class="nv-hs-t ${className}">${icon}<b>${escapeHtml(v)}</b><span>${escapeHtml(lb)}</span></div>`;
		let markup = [
			`<div class="nv-hs">`,
			`${tile(FLAME_SVG, status.due && status.done === status.due ? 'f' : 'f off', status.due ? `${status.done}/${status.due}` : phrase('nv.h.rest_short'), phrase('nv.d.today'))}`,
			`${tile(iconSvg('snowflake'), status.ice ? 'i' : 'i off', status.ice, phrase('nv.h.frozen'))}`,
			`${tile(iconSvg('trophy'), status.top && status.top.k.cur ? 'tr' : 'tr off', status.top ? status.top.k.cur : 0, phrase('nv.h.longest'))}`,
			`${tile(iconSvg('circle-check'), wkc, `${status.wk}%`, phrase('nv.h.week'))}</div>`,
		].join('');
		if (!state.hmsgHide) {
			markup += [
				`<div class="nv-talk">${mascotStar(activeModel[one].mood)}`,
				`<div class="nv-bub" aria-live="polite"><span class="nv-bubs">`,
				`${activeModel.map((match, count) => `<span class="nv-bubt${count === one ? ' on' : ''}"${count === one ? '' : ' aria-hidden="true"'}>${escapeHtml(match.tx)}</span>`).join('')}`,
				`</span>`,
				`${activeModel.length > 1 ? `<button type="button" class="nv-bubn" data-act="hmsg" aria-label="${escapeHtml(phrase('nv.h.next_line'))}">${activeModel.map((_, count) => `<i${count === one ? ' class="on"' : ''}></i>`).join('')}${iconSvg('chevron-right')}</button>` : ''}`,
				`</div><button type="button" class="nv-x nv-bubx" data-act="hmsgx" aria-label="`,
				`${escapeHtml(phrase('nv.h.hide_line'))}">${iconSvg('x')}</button></div>`,
			].join('');
		}
		return markup;
	}
	function habitRowHtml(rec) {
		const todo = rec.raw,
			prop = habitDay(todo, todayIso());
		const nextItem =
			prop.rest && !prop.doneToday
				? phrase('nv.h.rest_today') +
					(prop.next
						? ` · ${phrase('nv.rep.next', { t: whenLabelFor(prop.next, todo.time) })}`
						: '')
				: prop.doneToday
					? phrase('nv.rep.done_today') +
						(prop.next
							? ` · ${phrase('nv.rep.next', { t: whenLabelFor(prop.next, todo.time) })}`
							: '')
					: phrase('nv.rep.next', { t: whenLabelFor(todayIso(), todo.time) });
		return [
			`<div class="nv-rrow habit">${habitCheck(todo, 'big')}`,
			`<button type="button" class="nv-grow" data-open="${escapeHtml(rec.id)}">`,
			`<span class="nv-ti">${escapeHtml(rec.title)}${streakBadge(todo)}</span>`,
			`<span class="nv-sc">${escapeHtml(rec.sc)}</span><span class="nv-nx">`,
			`${escapeHtml(nextItem)}</span></button></div>`,
		].join('');
	}
	function habitListHtml() {
		const H = state.me.recurring.filter(
			(rec) => rec.habit && (!searchText() || rec.title.toLowerCase().indexOf(searchText()) >= 0),
		);
		const key = (rec) => {
			const todo = rec.raw,
				prop = habitDay(todo, todayIso());
			return (
				(prop.rest && !prop.doneToday ? '1' : '0') + (habitualTime(todo) || todo.time || '99:99')
			);
		};
		H.sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0));
		return (
			habitHeader() +
			(H.length
				? H.map(habitRowHtml).join('')
				: `<div class="nv-empty">${escapeHtml(phrase('nv.h.empty'))}</div>`)
		);
	}
	// Streak card under a habit's details: the big number, three tiles, a month calendar (rest days keep the
	// chain joined), the reminder choice and what Naota has learnt about the habit.
	function streakPanel(todo) {
		const prop = habitDay(todo, todayIso());
		if (!prop) return '';
		const todays = todayIso(),
			off = state.stkOff || 0,
			base = new Date(`${todays}T12:00:00`);
		base.setDate(1);
		base.setMonth(base.getMonth() + off);
		const Y = base.getFullYear(),
			Mo = base.getMonth(),
			first = isoDate(base),
			nDays = new Date(Y, Mo + 1, 0).getDate(),
			lead = (base.getDay() + 6) % 7;
		const startM = (todo.habit.start || prop.anchor).slice(0, 7),
			canPrev = first.slice(0, 7) > startM,
			canNext = off < 0;
		const near = (dayVal, dir) => {
			for (let x = shiftDays(dayVal, dir), count = 0; count < 40; x = shiftDays(x, dir), count++) {
				const status = prop.days[x];
				if (status === undefined) return dir > 0 ? 'end' : null;
				if (status !== 'r') return status;
			}
			return null;
		};
		const inChain = (dayVal) => {
			const status = prop.days[dayVal];
			if (status === 'f' || status === 'i') return true;
			if (status !== 'r') return false;
			const a = near(dayVal, -1),
				b2 = near(dayVal, 1);
			return (
				(a === 'f' || a === 'i') && (b2 === 'f' || b2 === 'i' || b2 === 'todo' || b2 === 'end')
			);
		};
		let cells = '',
			nDone = 0,
			nIce = 0,
			anyJ = false;
		for (let one = 0; one < lead; one++) cells += '<span class="sd e"></span>';
		for (let count = 1; count <= nDays; count++) {
			const dayVal = first.slice(0, 8) + twoDigits(count),
				status = prop.days[dayVal],
				wd = (lead + count - 1) % 7,
				doNaota = prop.by[dayVal] && prop.by[dayVal].by === 'naota';
			if (status === 'f') {
				nDone++;
				if (doNaota) anyJ = true;
			}
			if (status === 'i') nIce++;
			let className = 'sd';
			if (inChain(dayVal)) {
				className += ` ${status === 'r' ? 'rs' : status}`;
				if (!(wd > 0 && count > 1 && inChain(shiftDays(dayVal, -1)))) className += ' l';
				if (!(wd < 6 && count < nDays && inChain(shiftDays(dayVal, 1)))) className += ' rr';
			} else if (status === 'x') className += ' x';
			else if (!status) className += fallsOn(todo.repeat, prop.anchor, dayVal) ? ' fu' : ' fu off';
			else if (status === 'r') className += ' off';
			if (dayVal === todays) className += ' tdy';
			const edit = (dayVal === todays && status !== 'r') || dayVal === prop.last;
			const lab = phrase(
				status === 'f'
					? doNaota
						? 'nv.h.c_done_j'
						: 'nv.h.c_done'
					: status === 'i'
						? 'nv.h.c_ice'
						: status === 'x'
							? 'nv.h.c_lost'
							: status === 'todo'
								? 'nv.h.c_todo'
								: status === 'r'
									? 'nv.h.c_rest'
									: 'nv.h.c_later',
				{ d: `${count}/${Mo + 1}` },
			);
			cells +=
				(edit
					? [
							`<button type="button" class="${className}" data-act="hday" data-id="m:`,
							`${escapeHtml(todo.id)}" data-v="${dayVal}" aria-label="${escapeHtml(lab)}" title="`,
							`${escapeHtml(lab)}">`,
						].join('')
					: `<span class="${className}" title="${escapeHtml(lab)}">`) +
				count +
				(doNaota ? '<i class="nt-by"></i>' : '') +
				(edit ? '</button>' : '</span>');
		}
		const nextItem = prop.rest ? prop.next : todays;
		const msg = prop.frozen
			? [
					`<div class="nv-stk-msg">${iconSvg('snowflake')}<span>`,
					`${escapeHtml(phrase('nv.h.frozen_msg', { last: dayCountWord(prop.last, todays), next: dayCountWord(nextItem, todays) }))}</span></div>`,
				].join('')
			: '';
		const habitBox = todo.habit,
			ut = habitualTime(todo);
		let remind = [
			`<label class="nv-kv"><span>${iconSvg('bell')}${escapeHtml(phrase('nv.h.remind'))}`,
			`</span><select class="nv-psel" data-hrem="${escapeHtml(todo.id)}" aria-label="`,
			`${escapeHtml(phrase('nv.h.remind'))}">`,
			`${[
				['auto', 'nv.h.r_auto'],
				['time', 'nv.h.r_time'],
				['off', 'nv.h.r_off'],
			]
				.map(
					(opt) =>
						`<option value="${opt[0]}"${habitBox.remind === opt[0] ? ' selected' : ''}>${escapeHtml(phrase(opt[1]))}</option>`,
				)
				.join('')}`,
			`</select></label>`,
		].join('');
		if (habitBox.remind === 'time') {
			let opts = '';
			for (let j = 0; j < 48; j++) {
				const heading = `${twoDigits(Math.floor(j / 2))}:${j % 2 ? '30' : '00'}`;
				opts += `<option${heading === habitBox.at ? ' selected' : ''}>${heading}</option>`;
			}
			remind += [
				`<label class="nv-kv"><span>${iconSvg('clock')}${escapeHtml(phrase('nv.h.at'))}`,
				`</span><select class="nv-psel" data-hat="${escapeHtml(todo.id)}" aria-label="`,
				`${escapeHtml(phrase('nv.h.at'))}">${opts}</select></label>`,
			].join('');
		}
		if (habitBox.remind === 'auto') {
			const plan = prop.doneToday
				? phrase('nv.h.ai_done')
				: prop.frozen
					? phrase('nv.h.ai_ice', { t: nudgeTime(todo, prop) })
					: prop.rest
						? phrase('nv.h.ai_rest')
						: phrase('nv.h.ai_plan', { t: nudgeTime(todo, prop) });
			remind += [
				`<div class="nv-ai">${avatarHtml(CORE_SLUG, 20)}<span>`,
				`${escapeHtml((ut ? `${phrase('nv.h.ai_usual', { t: ut })} ` : '') + plan)}</span></div>`,
			].join('');
		}
		return [
			`<div class="nv-stk${prop.frozen ? ' frozen' : ''}`,
			`${prop.doneToday || (prop.rest && !prop.frozen) ? ' lit' : ''}">`,
			`<div class="nv-stk-top"><div><div class="nv-stk-n">${prop.cur}</div>`,
			`<div class="nv-stk-l">${escapeHtml(phrase('nv.h.days_lit'))}</div></div>`,
			`<span class="nv-stk-big">${prop.frozen ? iconSvg('snowflake') : FLAME_SVG}</span>`,
			`</div>${msg}<div class="nv-stk-tiles"><div><b>${nDone}</b><span>`,
			`${escapeHtml(phrase('nv.h.t_done'))}</span></div><div><b>${nIce}</b><span>`,
			`${escapeHtml(phrase('nv.h.frozen'))}</span></div><div><b>${prop.best}</b><span>`,
			`${escapeHtml(phrase('nv.h.longest'))}</span></div></div><div class="nv-stk-mh"><b>`,
			`${escapeHtml(base.toLocaleDateString(uiLocale(), { month: 'long', year: 'numeric' }))}`,
			`</b><span>`,
			`<button type="button" class="nv-x" data-act="hmon" data-v="-1" aria-label="`,
			`${escapeHtml(phrase('nv.dp.prev'))}"${canPrev ? '' : ' disabled'}>`,
			`${iconSvg('chevron-left')}</button>`,
			`<button type="button" class="nv-x" data-act="hmon" data-v="1" aria-label="`,
			`${escapeHtml(phrase('nv.dp.next'))}"${canNext ? '' : ' disabled'}>`,
			`${iconSvg('chevron-right')}</button></span></div><div class="nv-stk-cal">`,
			`${[1, 2, 3, 4, 5, 6, 0].map((w) => `<span class="wh">${escapeHtml(phrase(WEEKDAY_KEYS[w]))}</span>`).join('')}`,
			`${cells}</div>`,
			`${anyJ ? `<div class="nv-stk-leg"><i class="nt-by"></i>${escapeHtml(phrase('nv.h.by_naota'))}</div>` : ''}`,
			`<div class="nv-stk-rem">${remind}</div></div>`,
		].join('');
	}
	// Time of today's automatic nudge ("Naota reminds on its own"): 30 minutes after the usual or set time, or
	// 30 minutes before it while the streak is frozen.
	function nudgeTime(todo, prop) {
		let base = habitualTime(todo) || todo.time || todo.habit.at || '21:00',
			match = Number(base.slice(0, 2)) * 60 + Number(base.slice(3, 5));
		match = prop && prop.frozen ? Math.max(6 * 60, match - 30) : Math.min(23 * 60, match + 30);
		return `${twoDigits(Math.floor(match / 60))}:${twoDigits(match % 60)}`;
	}

	// Reminder settings from the old Scheduled page (level, call, read aloud, remember last), shown only when
	// the job will be a reminder: it has a time or a repeat, only reminds, or is an existing reminder being
	// edited.
	function reminderOptions(file) {
		if (file.script || (!file.edit && !file.date && !file.rule && file.mode !== 'remind'))
			return ''; // a script job keeps its own kind
		const box = (prop, label) =>
			[
				`<label class="nv-prep"><input type="checkbox" data-act="fset" data-k="${prop}`,
				`" data-v="${file[prop] ? '' : '1'}"${file[prop] ? ' checked' : ''}><span>`,
				`${escapeHtml(phrase(label))}</span></label>`,
			].join('');
		const lv = file.mq || 'full';
		return [
			`${
				file.mode === 'do'
					? `<div class="nv-fld"><span>${escapeHtml(phrase('nv.lp.mode'))}</span><div class="nv-seg" role="group">${[
							['suggest', 'nv.lp.m_suggest'],
							['auto', 'nv.lp.m_auto'],
							['full', 'nv.lp.m_full'],
						]
							.map(
								(opt) =>
									`<button type="button" data-act="fset" data-k="mq" data-v="${opt[0]}" aria-pressed="${lv === opt[0]}">${escapeHtml(phrase(opt[1]))}</button>`,
							)
							.join(
								'',
							)}</div><small class="nv-hint${lv === 'full' ? ' full' : ''}" role="status">${escapeHtml(phrase(LEVEL_NOTES[lv]))}</small></div>`
					: ''
			}`,
			`<div class="nv-fld nv-opts">${box('call', 'nv.f.call')}${box('speak', 'nv.f.speak')}`,
			`${file.mode === 'do' ? box('last', 'nv.f.last') : ''}</div>`,
		].join('');
	}

	// A job queued at once keeps the old board's "review the result when done" option, with its explanation
	// behind (i).
	function jobOptions(file) {
		if (file.edit || file.date || file.rule || file.mode !== 'do') return '';
		const J = window.NaotaInfo,
			more = phrase('info.more');
		return [
			`<div class="nv-fld nv-opts"><div class="nv-apr"><label class="nv-prep">`,
			`<input type="checkbox" data-act="fset" data-k="appr" data-v="${file.appr ? '' : '1'}`,
			`"${file.appr ? ' checked' : ''}><span>${escapeHtml(phrase('kanban.need_approve'))}`,
			`</span></label>${J ? J.btn(more) : ''}</div>`,
			`${J ? J.body(escapeHtml(phrase('kanban.need_approve_info'))) : ''}</div>`,
		].join('');
	}

	// Add form.
	function addFormHtml() {
		const file = state.form,
			me = file.who === 'me';
		const seg = (key, opts) =>
			[
				`<div class="nv-seg" role="group">`,
				`${opts.map((opt) => `<button type="button" data-act="fset" data-k="${key}" data-v="${opt[0]}" aria-pressed="${file[key] === opt[0]}">${opt[2] || ''}${escapeHtml(phrase(opt[1]))}</button>`).join('')}</div>`,
			].join('');
		const repTxt = file.rule
			? file.rule.unit === 'min' || file.rule.unit === 'hour'
				? phrase(file.rule.unit === 'min' ? 'nv.rep.every_min' : 'nv.rep.every_hours', {
						n: file.rule.n || 1,
					})
				: describeRepeat(file.rule)
			: phrase('nv.f.rep_none');
		const head = [
			`<div class="nv-scrim" data-act="close"></div>`,
			`<div class="nv-modal" role="dialog" aria-modal="true" aria-labelledby="nvFormT">`,
			`<form data-form="1"><div class="nv-mh"><h3 id="nvFormT">`,
			`${escapeHtml(file.loop ? phrase('nv.lp.edit') : file.edit ? phrase('nv.f.edit') : file.kind === 'appt' ? phrase('nv.ap.new') : me ? phrase('nv.f.new_me') : phrase('nv.f.new'))}`,
			`</h3><button type="button" class="nv-x" data-act="close" aria-label="`,
			`${escapeHtml(phrase('nv.close'))}">${iconSvg('x')}</button></div>`,
			`${
				file.edit || file.loop
					? ''
					: `<div class="nv-seg nv-kindseg" role="group">${[
							['task', 'circle-check', 'nv.ap.k_task'],
							['appt', 'calendar', 'nv.ap.k_appt'],
						]
							.map(
								(opt) =>
									`<button type="button" data-act="fset" data-k="kind" data-v="${opt[0]}" aria-pressed="${(file.kind || 'task') === opt[0]}">${iconSvg(opt[1])}${escapeHtml(phrase(opt[2]))}</button>`,
							)
							.join('')}</div>`
			}`,
		].join('');
		if (file.loop) {
			// Fields of a loop that the old Scheduled page let the owner edit directly.
			return [
				`${head}<label class="nv-fld"><span>${escapeHtml(phrase('nv.lp.name'))}</span>`,
				`<input class="nv-inp" id="nvLn" required value="${escapeHtml(file.name || '')}">`,
				`</label><label class="nv-fld"><span>${escapeHtml(phrase('nv.lp.body'))}</span>`,
				`<textarea class="nv-ta" id="nvW" required>${escapeHtml(file.text || '')}</textarea>`,
				`</label><div class="nv-fld"><span>${escapeHtml(phrase('nv.lp.mode'))}</span>`,
				`${seg('lmode', [
					['suggest', 'nv.lp.m_suggest'],
					['auto', 'nv.lp.m_auto'],
					['full', 'nv.lp.m_full'],
				])}`,
				`<small class="nv-hint${(file.lmode || 'full') === 'full' ? ' full' : ''}`,
				`" role="status">${escapeHtml(phrase(LEVEL_NOTES[file.lmode] || LEVEL_NOTES.full))}`,
				`</small></div><label class="nv-fld"><span>${escapeHtml(phrase('nv.lp.every'))}`,
				`</span>`,
				`<input class="nv-inp" id="nvIv" type="number" min="5" step="5" inputmode="numeric" value="`,
				`${escapeHtml(file.iv || '60')}"></label>`,
				`${file.err ? `<div class="nv-ferr" role="alert">${escapeHtml(file.err)}</div>` : ''}`,
				`<div class="nv-acts end">`,
				`<button type="button" class="nv-btn ghost" data-act="close">`,
				`${escapeHtml(phrase('nv.cancel'))}</button><button type="submit" class="nv-btn pri">`,
				`${escapeHtml(phrase('nv.save'))}</button></div></form></div>`,
			].join('');
		}
		if (file.kind === 'appt') {
			const dur = Number(file.dur || 60);
			return [
				`${head}<label class="nv-fld"><span>${escapeHtml(phrase('nv.ap.what'))}</span>`,
				`<input class="nv-inp" id="nvW" required placeholder="`,
				`${escapeHtml(phrase('nv.ap.what_ph'))}" value="${escapeHtml(file.text || '')}">`,
				`</label><div class="nv-fld"><span>${escapeHtml(phrase('nv.ap.start'))}</span>`,
				`<button type="button" class="nv-pick" data-act="pick-date" data-id="new">`,
				`${iconSvg('clock')}<span class="nv-lbl">`,
				`${escapeHtml(whenLabelFor(file.date, file.time))}</span>${iconSvg('chevron-right')}`,
				`</button></div><div class="nv-row2"><label class="nv-fld"><span>`,
				`${escapeHtml(phrase('nv.ap.dur'))}</span>`,
				`${durationSelect(dur, 'id="nvDur"').replace('class="nv-psel"', 'class="nv-inp"')}`,
				`</label><label class="nv-fld"><span>${escapeHtml(phrase('nv.ap.remind'))}</span>`,
				`${reminderSelect(file.remind || '15', 'id="nvRem"').replace('class="nv-psel"', 'class="nv-inp"')}`,
				`</label></div><div class="nv-row2"><div class="nv-fld"><span>`,
				`${escapeHtml(phrase('nv.k.repeat'))}</span>`,
				`<button type="button" class="nv-pick" data-act="pick-rep" data-id="new">`,
				`${iconSvg('repeat')}<span class="nv-lbl">${escapeHtml(repTxt)}</span>`,
				`${iconSvg('chevron-right')}</button></div></div>${formTagList(file)}`,
				`<details class="nv-more2"${file.loc ? ' open' : ''}><summary>${iconSvg('map-pin')}`,
				`${escapeHtml(phrase('nv.ap.where'))}</summary>`,
				`<input class="nv-inp" id="nvLoc" placeholder="`,
				`${escapeHtml(phrase('nv.ap.where_ph'))}" value="${escapeHtml(file.loc || '')}">`,
				`</details><label class="nv-prep"><input type="checkbox" id="nvPrep"`,
				`${file.prep ? ' checked' : ''} data-act="fset" data-k="prep" data-v="`,
				`${file.prep ? '' : '1'}">${avatarHtml(CORE_SLUG, 18)}<span>`,
				`${escapeHtml(phrase('nv.ap.prep'))}</span></label>`,
				`${file.prep ? `<input class="nv-inp" id="nvPrepT" placeholder="${escapeHtml(phrase('nv.ap.prep_ph'))}" value="${escapeHtml(file.prepT || '')}">` : ''}`,
				`${file.err ? `<div class="nv-ferr" role="alert">${escapeHtml(file.err)}</div>` : ''}`,
				`<div class="nv-acts end">`,
				`<button type="button" class="nv-btn ghost" data-act="close">`,
				`${escapeHtml(phrase('nv.cancel'))}</button><button type="submit" class="nv-btn pri">`,
				`${escapeHtml(phrase('nv.ap.add'))}</button></div></form></div>`,
			].join('');
		}
		return [
			`${head}<label class="nv-fld"><span>${escapeHtml(phrase('nv.f.what'))}</span>`,
			`<textarea class="nv-ta" id="nvW" required placeholder="`,
			`${escapeHtml(me ? phrase('nv.f.what_ph_me') : phrase('nv.f.what_ph'))}">`,
			`${escapeHtml(file.text || '')}</textarea></label>`,
			`${
				file.edit
					? ''
					: `<div class="nv-fld"><span>${escapeHtml(phrase('nv.f.who'))}</span>${seg('who', [
							['me', 'nv.me', iconSvg('circle-user')],
							['ai', 'nv.naota', mascotMini()],
						])}</div>`
			}`,
			`${
				me || file.script
					? ''
					: `<div class="nv-fld"><span>${escapeHtml(phrase('nv.k.how'))}</span>${seg('mode', [
							['do', 'nv.mode.do'],
							['remind', 'nv.mode.remind'],
						])}</div>`
			}`,
			`<div class="nv-row2"><div class="nv-fld"><span>${escapeHtml(phrase('nv.k.when'))}`,
			`</span><button type="button" class="nv-pick" data-act="pick-date" data-id="new">`,
			`${iconSvg('clock')}<span class="nv-lbl">`,
			`${escapeHtml(file.date ? whenLabelFor(file.date, file.time) : me ? phrase('nv.d.none') : phrase('nv.f.asap'))}`,
			`</span>${iconSvg('chevron-right')}</button></div><div class="nv-fld"><span>`,
			`${escapeHtml(phrase('nv.k.repeat'))}</span>`,
			`<button type="button" class="nv-pick" data-act="pick-rep" data-id="new"`,
			`${file.edit && file.cronLocked ? ' disabled' : ''}>${iconSvg('repeat')}`,
			`<span class="nv-lbl">${escapeHtml(repTxt)}</span>${iconSvg('chevron-right')}`,
			`</button></div></div>`,
			`${
				me && file.rule && file.rule.unit !== 'min' && file.rule.unit !== 'hour'
					? `<div class="nv-fld"><span>${escapeHtml(phrase('nv.h.kind'))}</span>${seg('habit', [
							['', 'nv.l.rep', iconSvg('repeat')],
							['1', 'nv.l.habit', iconSvg('flame', 'c-habit')],
						])}</div>`
					: ''
			}`,
			`${me ? formTagList(file) : reminderOptions(file) + jobOptions(file)}`,
			`${file.err ? `<div class="nv-ferr" role="alert">${escapeHtml(file.err)}</div>` : ''}`,
			`<div class="nv-acts end">`,
			`<button type="button" class="nv-btn ghost" data-act="close">`,
			`${escapeHtml(phrase('nv.cancel'))}</button><button type="submit" class="nv-btn pri">`,
			`${escapeHtml(file.edit ? phrase('nv.save') : me ? phrase('nv.f.add') : phrase('nv.f.give'))}`,
			`</button></div></form></div>`,
		].join('');
	}
	function showForm(entry) {
		if (entry && entry.src === 'loop') {
			const loop = entry.raw || {};
			state.form = {
				loop: entry.ref,
				name: loop.name || entry.ref,
				text: loop.body || '',
				lmode: loop.mode || 'full',
				iv: String(loop.interval_min || 60),
			};
		} else if (entry && entry.src === 'reminder') {
			const raw = entry.raw || {},
				ts = dateTimeOf(raw.due_at);
			state.form = {
				edit: entry.ref,
				who: 'ai',
				text: raw.text || entry.title,
				mode: raw.mode === 'notify' ? 'remind' : 'do',
				date: ts.date,
				time: ts.time,
				rule: null,
				cronLocked: !!(raw.cron || raw.repeat_min),
				mq: raw.muc_quyen || 'full',
				call: raw.call ? '1' : '',
				speak: raw.speak ? '1' : '',
				last: raw.remember_last ? '1' : '',
				script: raw.mode === 'script',
			};
		} else {
			const inHabit =
				state.tab === 'me' &&
				(state.view === 'habit' || (state.phone.screen === 'list' && state.phone.list === 'habit'));
			state.form = {
				who: state.tab === 'me' ? 'me' : 'ai',
				text: '',
				mode: 'do',
				date: null,
				time: '',
				rule: inHabit ? { unit: 'day', n: 1 } : null,
				habit: inHabit ? '1' : '',
				tags:
					state.view.indexOf('proj:') === 0
						? [state.view.slice(5)]
						: state.phone.screen === 'list' && String(state.phone.list).indexOf('proj:') === 0
							? [state.phone.list.slice(5)]
							: [],
			};
		}
		state.layer = 'form';
		drawLayer();
		const w = state.root.querySelector('#nvW');
		if (w) w.focus();
	}
	function saveFormDraft() {
		if (!state.form) return;
		const grp = (sel) => state.root.querySelector(sel);
		if (grp('#nvW')) state.form.text = grp('#nvW').value;
		if (grp('#nvDur')) state.form.dur = grp('#nvDur').value;
		if (grp('#nvRem')) state.form.remind = grp('#nvRem').value;
		if (grp('#nvLoc')) state.form.loc = grp('#nvLoc').value;
		if (grp('#nvPrepT')) state.form.prepT = grp('#nvPrepT').value;
		if (grp('#nvLn')) state.form.name = grp('#nvLn').value;
		if (grp('#nvIv')) state.form.iv = grp('#nvIv').value;
	}
	async function sendAddForm() {
		saveFormDraft();
		const file = state.form,
			textValue = (file.text || '').trim();
		if (!textValue) return;
		let b = activeBrain(),
			rec;
		if (file.loop) {
			rec = await sendForm('/loops', {
				brain: b,
				slug: file.loop,
				name: (file.name || '').trim() || file.loop,
				body: textValue,
				mode: file.lmode || 'full',
				interval_min: String(Math.max(5, Number(file.iv) || 60)),
			});
		} else if (file.edit) {
			const fields = file.script
				? { id: file.edit, brain: b, text: textValue }
				: {
						id: file.edit,
						brain: b,
						text: textValue,
						mode: file.mode === 'remind' ? 'notify' : 'task',
						muc_quyen: file.mq || 'full',
						call: file.call ? 'true' : 'false',
						speak: file.speak ? 'true' : 'false',
						remember_last: file.mode === 'do' && file.last ? 'true' : 'false',
					};
			if (!file.cronLocked && file.date) fields.at = `${file.date}T${file.time || '08:00'}`;
			rec = await sendForm('/reminders/update', fields);
		} else if (file.kind === 'appt') {
			if (!file.date || !file.time) {
				file.err = phrase('nv.ap.need_time');
				drawLayer();
				return;
			}
			const end = fromMinutes(toMinutes(file.time) + Number(file.dur || 60));
			rec = await sendJson('/my-tasks', {
				brain: b,
				kind: 'appt',
				title: textValue,
				date: file.date,
				time: file.time,
				end: end,
				remind: String(file.remind || '15'),
				location: file.loc || '',
				repeat:
					file.rule && file.rule.unit !== 'min' && file.rule.unit !== 'hour' ? file.rule : null,
				tags: file.tags || [],
				prep: file.prep ? file.prepT || phrase('nv.ap.prep_default') : '',
			});
			if (rec && rec.ok !== false && file.prep) {
				// "Ask Naota to prepare" makes a reminder that does the job 30 minutes before the start.
				const at = fromMinutes(toMinutes(file.time) - 30);
				await makeReminder(
					`${file.prepT || phrase('nv.ap.prep_default')} (${textValue}, ${file.date} ${file.time})`,
					'do',
					file.date,
					at,
					null,
				);
			}
		} else if (file.who === 'me') {
			const myRule =
				file.rule && file.rule.unit !== 'min' && file.rule.unit !== 'hour' ? file.rule : null;
			rec = await sendJson('/my-tasks', {
				brain: b,
				title: textValue,
				date: file.date || (myRule && file.habit ? todayIso() : null),
				time: file.date ? file.time : '',
				repeat: myRule,
				tags: file.tags || [],
				habit: myRule && file.habit ? { start: todayIso(), remind: 'auto' } : null,
			});
		} else if (!file.date && !file.rule && file.mode === 'do') {
			rec = await sendForm('/kanban/task', {
				brain: b,
				title: textValue.slice(0, 120),
				intent: textValue,
				priority: 2,
				needs_approval: file.appr ? '1' : '0',
			});
		} else {
			rec = await makeReminder(textValue, file.mode, file.date, file.time, file.rule, {
				muc_quyen: file.mq || 'full',
				call: !!file.call,
				speak: !!file.speak,
				remember_last: file.mode === 'do' && !!file.last,
			});
			if (rec === null) return;
		}
		if (rec && rec.ok === false) {
			file.err = rec.error || phrase('nv.err.generic');
			drawLayer();
			return;
		}
		state.layer = null;
		state.form = null;
		drawLayer();
		notify(
			file.edit || file.loop
				? phrase('nv.saved')
				: file.kind === 'appt'
					? phrase('nv.ap.added')
					: file.who === 'me'
						? file.habit && file.rule
							? phrase('nv.h.added')
							: phrase('nv.f.added')
						: phrase('nv.f.given'),
		);
		await refreshData();
		draw();
		queuePoll();
	}
	async function makeReminder(textValue, mode, date, time, rule, opts) {
		const body = Object.assign(
			{
				brain: activeBrain(),
				text: textValue,
				label: textValue.slice(0, 80),
				mode: mode === 'remind' ? 'notify' : 'task',
				muc_quyen: 'full',
				created_by: 'dashboard',
			},
			opts || {},
			reminderSchedule(rule, date || todayIso(), time || '08:00'),
		);
		let rec = await sendJson('/reminders', body);
		if (rec && rec.ok === false && rec.can_force) {
			if (!window.confirm(`${rec.error}\n\n${phrase('nv.f.force')}`)) return null;
			body.allow_no_channel = true;
			rec = await sendJson('/reminders', body);
		}
		return rec;
	}

	// Picker state.
	function pickerValues(id) {
		if (id === 'new')
			return {
				date: state.form.date,
				time: state.form.time,
				rule: state.form.rule,
				naota: state.form.who !== 'me',
			};
		const entry = findItem(id),
			todo = entry && entry.raw;
		return {
			date: (entry.occ && todo.repeat ? entry.occ : todo.date) || null,
			time: todo.time || '',
			rule: todo.repeat || null,
			naota: false,
			task: todo,
		};
	}
	async function applyChoice(id, patch) {
		if (id === 'new') {
			Object.assign(state.form, patch);
			state.sheet = null;
			drawLayer();
			return;
		}
		if (state.sheet && state.sheet.once) return rescheduleMissed(id, patch);
		const entry = findItem(id);
		if (!entry) return;
		const todo = entry.raw,
			before = { date: todo.date, time: todo.time, repeat: todo.repeat };
		const body = { __url: '/my-tasks/update', id: todo.id };
		if ('date' in patch) {
			body.date = patch.date;
			body.time = patch.date ? patch.time || '' : '';
		}
		// A starred task moved to another day keeps the star only if that day still has room for one.
		if (
			todo.star &&
			'date' in patch &&
			patch.date !== todo.date &&
			(!patch.date || starredOn(state.me, patch.date).length >= STARS_PER_DAY)
		) {
			body.star = false;
			before.star = true;
		}
		if (todo.kind === 'appt' && 'date' in patch) {
			// Moving an appointment's start keeps its length.
			if (!patch.date || !patch.time) {
				state.sheet = null;
				notify(phrase('nv.ap.need_time'));
				drawLayer();
				return;
			}
			body.end = fromMinutes(
				toMinutes(patch.time) + Math.max(5, toMinutes(todo.end) - toMinutes(todo.time)),
			);
		}
		if ('rule' in patch) {
			body.repeat = patch.rule;
			if (patch.rule && !todo.date && !body.date) body.date = todayIso();
		}
		state.sheet = null;
		await runAction(ownerCall(body), phrase('nv.saved'), () =>
			ownerCall(
				Object.assign(
					{
						__url: '/my-tasks/update',
						id: todo.id,
						date: before.date,
						time: before.time,
						repeat: before.repeat,
					},
					before.star ? { star: true } : {},
				),
			),
		);
	}

	// Moving a missed repeat moves just that time: a one-off copy goes on the chosen day and the missed day is
	// skipped.
	async function rescheduleMissed(id, patch) {
		const entry = findItem(id);
		if (!entry) return;
		const todo = entry.raw,
			day = ownerRef(id).date || entry.occ || todayIso(),
			sk = Object.assign({}, todo.skip_dates || {});
		sk[day] = 1;
		state.sheet = null;
		let made = null;
		const body = {
			__url: '/my-tasks',
			title: todo.title,
			date: patch.date || null,
			time: patch.date ? patch.time || '' : '',
			tags: tagList(todo),
		};
		if (todo.kind === 'appt') {
			// A moved appointment time stays an appointment with the same length, place and reminder.
			if (!patch.date || !patch.time) {
				drawLayer();
				notify(phrase('nv.ap.need_time'));
				return;
			}
			Object.assign(body, {
				kind: 'appt',
				end: fromMinutes(
					toMinutes(patch.time) +
						Math.max(5, toMinutes(todo.end || todo.time) - toMinutes(todo.time) || 60),
				),
				location: todo.location || '',
				remind: todo.remind || '',
			});
		}
		await runAction(
			ownerCall(body).then((rec) => {
				made = rec;
				return ownerCall({ __url: '/my-tasks/update', id: todo.id, skip_dates: sk });
			}),
			patch.date
				? phrase('nv.pu.ok_move_once', { d: dayTitle(patch.date).toLowerCase() })
				: phrase('nv.pu.ok_move_once_none'),
			() =>
				Promise.all([
					ownerCall({ __url: '/my-tasks/update', id: todo.id, skip_dates: todo.skip_dates || {} }),
					made && made.task ? ownerCall({ __url: '/my-tasks/delete', id: made.task.id }) : null,
				]),
		);
	}

	// Actions.
	function ownerRef(id) {
		const pr = id.split(':');
		return { id: pr[1], date: pr[2] || '' };
	}
	// One click or key from the page: run the handler that owns this action.
	async function performAction(a, id, node) {
		const handler = ACTION_HANDLERS[a];
		if (!handler) return;
		return handler(a, id, node, id ? findItem(id) : null, activeBrain());
	}
	// Which handler takes each action name.
	const ACTION_HANDLERS = {
		check: tickActions,
		uncheck: tickActions,
		run: naotaJobActions,
		stop: naotaJobActions,
		rrun: naotaJobActions,
		rstop: naotaJobActions,
		rtog: naotaJobActions,
		'm-rtog': naotaJobActions,
		'm-gopen': itemMenuActions,
		'm-skip': itemMenuActions,
		'm-edit': itemMenuActions,
		'm-open': itemMenuActions,
		'm-cancel': itemMenuActions,
		'm-del': itemMenuActions,
		'm-move': itemMenuActions,
		'm-copy': itemMenuActions,
		'move-to': itemMenuActions,
		'copy-to': itemMenuActions,
		tonaota: itemMenuActions,
		'm-tonaota': itemMenuActions,
		'm-tome': itemMenuActions,
		grant: reviewActions,
		approve: reviewActions,
		accfix: reviewActions,
		accok: reviewActions,
		resolve: reviewActions,
		here: reviewActions,
		gochan: reviewActions,
		orch: reviewActions,
		overall: reviewActions,
		hrest: habitActions,
		hday: habitActions,
		hmon: habitActions,
		hmsg: habitActions,
		hmsgx: habitActions,
		htog: habitActions,
		pmove: organizeActions,
		tagpick: organizeActions,
		tagtog: organizeActions,
		subfold: organizeActions,
		subck: organizeActions,
		subdel: organizeActions,
		notelink: organizeActions,
		nlpick: organizeActions,
		pnew: organizeActions,
		pmenu: organizeActions,
		pedit: organizeActions,
		pcol: organizeActions,
		pdel: organizeActions,
		pin: organizeActions,
		star: rhythmActions,
		'tri-move': rhythmActions,
		'tri-skip': rhythmActions,
		'stk-today': rhythmActions,
		'stk-split': rhythmActions,
		'stk-del': rhythmActions,
		'stk-move': rhythmActions,
		'pu-clean': rhythmActions,
		'pu-today': rhythmActions,
		'pu-habit': rhythmActions,
		'pu-star': rhythmActions,
		pmsg: rhythmActions,
		pmsgx: rhythmActions,
		sug: rhythmActions,
		'plan-tom': pickerActions,
		'pick-date': pickerActions,
		'pick-rep': pickerActions,
		'dp-set': pickerActions,
		'dp-mon': pickerActions,
		'dp-clear': pickerActions,
		'dp-ok': pickerActions,
		'rp-day': pickerActions,
		'rp-clear': pickerActions,
		'rp-ok': pickerActions,
	};
	// Ticking and unticking the owner's tasks, habits included.
	async function tickActions(a, id, node, entry, b) {
		switch (a) {
			case 'check':
			case 'uncheck': {
				let match = ownerRef(id),
					todo = entry && entry.raw,
					date = match.date || (todo && todo.repeat ? entry.occ || todayIso() : '');
				if (todo && todo.repeat && entry.sc) date = todayIso();
				const on = a === 'check';
				if (on && todo && isHabit(todo) && date === todayIso()) {
					// A habit ticked today lights up with a short pop (melting first if it was frozen) and one short vibration.
					const habitKey = habitDay(todo, todayIso());
					if (habitKey.rest) return performAction('hrest', id);
					state.lit = { id: todo.id, ice: habitKey.frozen };
					state.hmsg = 0;
					// Melting breaks the ice into blue shards before the flame; lighting throws orange sparks.
					playSound(habitKey.frozen ? 'thaw' : 'lit');
					if (node && node.getBoundingClientRect) {
						const habitBox = node.getBoundingClientRect();
						sparkBurst(
							habitBox.left + habitBox.width / 2,
							habitBox.top + habitBox.height / 2,
							false,
							habitKey.frozen ? 'ice' : 'fire',
						);
					}
					try {
						if (navigator.vibrate) navigator.vibrate(12);
					} catch (evt) {
						/* desktop has no vibration */
					}
					clearTimeout(state.litT);
					state.litT = setTimeout(() => {
						if (state) {
							state.lit = null;
							draw();
						}
					}, 700);
					const res = await runAction(
						ownerCall({ __url: '/my-tasks/check', id: match.id, date: date }),
						'',
						null,
					);
					if (res && res.ok !== false) {
						const k2 = habitDay(res.task, todayIso());
						notify(
							(habitKey.frozen ? `${phrase('nv.h.thawed')} ` : '') +
								phrase('nv.h.lit', { n: k2.cur }),
							() => {
								ownerCall({ __url: '/my-tasks/uncheck', id: match.id, date: date })
									.then(refreshData)
									.then(draw);
							},
						);
					}
					return;
				}
				if (on && entry && isPlainTask(entry)) return tickWithReward(entry, id, match, date, node);
				return runAction(
					ownerCall({
						__url: on ? '/my-tasks/check' : '/my-tasks/uncheck',
						id: match.id,
						date: date,
					}),
					on ? phrase('nv.ok.done', { t: entry ? entry.title : '' }) : phrase('nv.ok.undone'),
					() =>
						ownerCall({
							__url: on ? '/my-tasks/uncheck' : '/my-tasks/check',
							id: match.id,
							date: date,
						}),
				);
			}
		}
	}
	// Running, stopping and pausing Naota's jobs, reminders and loops.
	async function naotaJobActions(a, id, node, entry, b) {
		switch (a) {
			case 'run':
				if (!entry) return;
				if (entry.src === 'kanban')
					return runAction(
						sendForm('/kanban/run', { brain: b, id: entry.ref }),
						phrase('nv.ok.run'),
					);
				if (entry.src === 'reminder')
					return runAction(
						sendForm('/reminders/run-now', { brain: b, id: entry.ref }),
						phrase('nv.ok.run'),
					);
				if (entry.src === 'loop')
					return runAction(
						sendForm('/loops/run-now', { brain: b, slug: entry.ref }),
						phrase('nv.ok.run'),
					);
				return;
			case 'stop':
				if (!entry) return;
				if (entry.src === 'kanban')
					return runAction(
						sendForm('/kanban/task/cancel', { brain: b, id: entry.ref }),
						phrase('nv.ok.stop'),
					);
				if (entry.src === 'reminder')
					return runAction(sendForm('/reminders/stop', { id: entry.ref }), phrase('nv.ok.stop'));
				if (entry.src === 'loop')
					return runAction(sendForm('/loops/stop', { brain: b }), phrase('nv.ok.stop'));
				return;
			case 'rrun':
				if (!entry) return;
				if (entry.src === 'reminder')
					return runAction(
						sendForm('/reminders/run-now', { brain: b, id: entry.ref }),
						phrase('nv.ok.run'),
					);
				if (entry.src === 'loop')
					return runAction(
						sendForm('/loops/run-now', { brain: b, slug: entry.ref }),
						phrase('nv.ok.run'),
					);
				if (entry.src === 'watch')
					return runAction(
						sendJson('/watch/action', { id: entry.ref, action: 'check_now', brain: b }),
						phrase('nv.ok.run'),
					);
				return;
			case 'rstop':
				return performAction('stop', id);
			case 'rtog':
			case 'm-rtog': {
				const rec = state.ai.recurring.find((x) => x.id === id);
				if (!rec) return;
				state.sheet = null;
				const wasOn = rec.on;
				return runAction(
					flipRepeat(rec, !wasOn),
					wasOn ? phrase('nv.ok.paused') : phrase('nv.ok.resumed'),
					() => flipRepeat(rec, wasOn),
				);
			}
		}
	}
	// Item menu: open, skip, edit, cancel, delete, move or copy to another brain, hand over.
	async function itemMenuActions(a, id, node, entry, b) {
		switch (a) {
			case 'm-gopen':
				state.sheet = null;
				if (entry && entry.raw && /^https:\/\//.test(entry.raw.link || ''))
					window.open(entry.raw.link, '_blank', 'noopener');
				return drawLayer();
			case 'm-skip':
				state.sheet = null;
				return runAction(
					sendForm('/reminders/skip', { brain: b, id: entry.ref }),
					phrase('nv.ok.skip'),
				);
			case 'm-edit':
				state.sheet = null;
				if (entry.src === 'mine') {
					state.sel =
						window.innerWidth > 760 ? entry.id.replace(/^m[odn]:([^:]+):.*$/, 'm:$1') : state.sel;
					drawLayer();
					if (window.innerWidth <= 760) showDetail(entry.id);
					const te = state.root.querySelector('.nv-titleed');
					if (te) te.focus();
					return;
				}
				state.sel = null;
				drawLayer();
				return showForm(entry);
			case 'm-open':
				state.sheet = null;
				return showDetail(`m:${ownerRef(id).id}`);
			case 'm-cancel':
				state.sheet = null;
				state.sel = null;
				if (entry.src === 'kanban')
					return deferWithUndo(id, phrase('nv.ok.cancelled'), () =>
						sendForm('/kanban/task/cancel', { brain: b, id: entry.ref }),
					);
				return deferWithUndo(id, phrase('nv.ok.cancelled'), () =>
					sendForm('/reminders/cancel', { brain: b, id: entry.ref }),
				);
			case 'm-del':
				state.sheet = null;
				state.sel = null;
				if (entry.src === 'mine') {
					return runAction(
						ownerCall({ __url: '/my-tasks/delete', id: entry.raw.id }),
						phrase('nv.ok.deleted'),
						(res) => ownerCall({ __url: '/my-tasks/restore', task: res.task }),
					);
				}
				return deferWithUndo(id, phrase('nv.ok.deleted'), () => {
					if (entry.src === 'kanban')
						return sendForm('/kanban/task/delete', { brain: b, id: entry.ref });
					if (entry.src === 'reminder')
						return sendForm('/reminders/delete', { brain: b, id: entry.ref });
					if (entry.src === 'loop') return sendForm('/loops/delete', { brain: b, slug: entry.ref });
					return sendJson('/watch/action', { id: entry.ref, action: 'delete', brain: b });
				});
			case 'm-move':
			case 'm-copy':
				state.sheet = { kind: a.slice(2), id: id };
				return drawLayer();
			case 'move-to':
			case 'copy-to': {
				const to = node.dataset.v;
				state.sheet = null;
				state.sel = null;
				if (entry.src === 'mine')
					return runAction(
						ownerCall({
							__url: '/my-tasks/move',
							id: entry.raw.id,
							from_brain: b,
							to_brain: to,
							copy: a === 'copy-to',
						}),
						a === 'copy-to' ? phrase('nv.ok.copied') : phrase('nv.ok.moved'),
					);
				if (entry.src === 'reminder')
					return runAction(
						sendForm('/reminders/move', { id: entry.ref, from_brain: b, to_brain: to }),
						phrase('nv.ok.moved'),
					);
				if (entry.src === 'loop')
					return runAction(
						sendForm('/loops/move', { slug: entry.ref, from_brain: b, to_brain: to }),
						phrase('nv.ok.moved'),
					);
				return;
			}
			case 'tonaota':
			case 'm-tonaota':
				return handToNaota(entry);
			case 'm-tome':
				return takeBack(entry);
		}
	}
	// Answers to jobs waiting on the owner, and the switches above the lists.
	async function reviewActions(a, id, node, entry, b) {
		switch (a) {
			case 'grant':
				if (!window.confirm(phrase('kanban.confirm_grant'))) return;
				return runAction(
					sendForm('/kanban/task/grant', { brain: b, id: entry.ref }),
					phrase('nv.ok.granted'),
				);
			case 'approve':
				return runAction(
					sendForm('/kanban/task/move', { brain: b, id: entry.ref, status: 'done' }),
					phrase('nv.ok.approved'),
				);
			case 'accfix':
				return runAction(
					sendForm('/kanban/task/acceptance', { brain: b, id: entry.ref, decision: 'fix' }),
					phrase('nv.ok.accfix'),
				);
			case 'accok':
				return runAction(
					sendForm('/kanban/task/acceptance', { brain: b, id: entry.ref, decision: 'accept' }),
					phrase('nv.ok.accok'),
				);
			case 'resolve':
				return runAction(sendJson('/incidents/resolve', { id: id }), phrase('nv.ok.resolved'));
			case 'here':
				return runAction(
					sendForm('/schedules/this-machine', { runs: node.dataset.v }),
					node.dataset.v === '1' ? phrase('nv.here.start_ok') : phrase('nv.here.stop_ok'),
				);
			case 'gochan':
				if (window.NaotaNav && window.NaotaNav.go) window.NaotaNav.go('channels');
				return;
			case 'orch':
				return runAction(
					sendForm('/kanban/orchestration', { brain: b, mode: node.dataset.v }),
					node.dataset.v === 'off' ? phrase('nv.orch.off_ok') : phrase('nv.orch.on_ok'),
				);
			case 'overall': {
				const bucket = state.me.items.filter((one) => one.over && one.id.indexOf('m:') === 0);
				const prev = bucket.map((one) => ({ id: one.raw.id, date: one.raw.date }));
				await Promise.all(
					prev.map((x) => ownerCall({ __url: '/my-tasks/update', id: x.id, date: todayIso() })),
				);
				return runAction(
					Promise.resolve({ ok: true }),
					phrase('nv.ok.moved_all', { n: bucket.length }),
					() =>
						Promise.all(
							prev.map((x) => ownerCall({ __url: '/my-tasks/update', id: x.id, date: x.date })),
						),
				);
			}
		}
	}
	// Habits: rest days, calendar months, the mascot's line, the reminder switch.
	async function habitActions(a, id, node, entry, b) {
		switch (a) {
			case 'hrest': {
				const hk3 = habitDay(entry.raw, todayIso());
				notify(
					phrase('nv.h.rest_toast') +
						(hk3 && hk3.next
							? ` ${phrase('nv.h.next_session', { d: dayCountWord(hk3.next, todayIso()) })}`
							: ''),
				);
				return;
			}
			case 'hday': {
				const todays = node.dataset.v,
					heading = entry.raw,
					isOn = !!(heading.done_dates || {})[todays];
				state.hmsg = 0;
				return runAction(
					ownerCall({
						__url: isOn ? '/my-tasks/uncheck' : '/my-tasks/check',
						id: heading.id,
						date: todays,
					}),
					isOn
						? phrase('nv.ok.undone')
						: phrase('nv.h.filled', { d: dayCountWord(todays, todayIso()) }),
				);
			}
			case 'hmon':
				state.stkOff = Math.min(0, (state.stkOff || 0) + Number(node.dataset.v));
				return (drawLayer(), drawPhone());
			case 'hmsg':
				state.hmsg = (state.hmsg || 0) + 1;
				return draw();
			case 'hmsgx':
				state.hmsgHide = true;
				writeStored('hmsgx', todayIso());
				notify(phrase('nv.h.hidden_today'));
				return draw();
			case 'htog': {
				const th = entry.raw,
					habitBox = th.habit;
				const next = isHabit(th)
					? Object.assign({}, habitBox, { off: true })
					: habitBox
						? Object.assign({}, habitBox, { off: false })
						: { start: todayIso(), remind: 'auto' };
				if (next.off === false) delete next.off;
				return runAction(
					ownerCall({ __url: '/my-tasks/update', id: th.id, habit: next }),
					isHabit(th)
						? phrase('nv.h.to_rep')
						: habitBox
							? phrase('nv.h.back_habit')
							: phrase('nv.h.to_habit'),
					() => ownerCall({ __url: '/my-tasks/update', id: th.id, habit: habitBox || null }),
				);
			}
		}
	}
	// Tags, subtasks, note links and pinning.
	async function organizeActions(a, id, node, entry, b) {
		switch (a) {
			case 'pmove': {
				const nb = tagSiblings(id),
					j = nb.i + Number(node.dataset.v),
					ids = nb.L.map((x) => x.id);
				if (j < 0 || j >= ids.length) return;
				ids.splice(j, 0, ids.splice(nb.i, 1)[0]);
				await sortTags(ids);
				if (state.sheet && state.sheet.kind === 'pmenu') drawLayer();
				return;
			}
			case 'tagpick':
				if (id === 'new') saveFormDraft();
				state.sheet = { kind: 'tags', id: id };
				return drawLayer();
			case 'tagtog': {
				const tv = node.dataset.v;
				if (id === 'new') {
					const ft = (state.form.tags || []).slice(),
						fi = ft.indexOf(tv);
					if (fi >= 0) ft.splice(fi, 1);
					else ft.push(tv);
					state.form.tags = ft;
					return drawLayer();
				}
				const tt0 = ownerTask(id);
				if (!tt0) return;
				const tg0 = tagList(tt0),
					ti = tg0.indexOf(tv);
				if (ti >= 0) tg0.splice(ti, 1);
				else tg0.push(tv);
				return runAction(ownerCall({ __url: '/my-tasks/update', id: id, tags: tg0 }), '');
			}
			case 'subfold':
				state.subOpen = state.subOpen || {};
				state.subOpen[id] = !state.subOpen[id];
				return draw();
			case 'subck':
			case 'subdel': {
				const st0 = ownerTask(id);
				if (!st0) return;
				const si = Number(node.dataset.v),
					old = (st0.subs || []).map((x) => ({ t: x.t, done: !!x.done }));
				const nsub =
					a === 'subck'
						? old.map((x, prop) => (prop === si ? { t: x.t, done: !x.done } : x))
						: old.filter((x, prop) => prop !== si);
				return runAction(
					ownerCall({ __url: '/my-tasks/update', id: id, subs: nsub }),
					a === 'subdel' ? phrase('nv.sub.deleted') : '',
					a === 'subdel' ? () => ownerCall({ __url: '/my-tasks/update', id: id, subs: old }) : null,
				);
			}
			case 'notelink':
				state.sheet = { kind: 'note', id: id, q: '' };
				drawLayer();
				setTimeout(() => {
					const one = state.root.querySelector('[data-nlq]');
					if (one) one.focus();
				}, 0);
				return;
			case 'nlpick': {
				const nt = ownerTask(id);
				if (!nt) return;
				const ta = state.root.querySelector(`[data-mnotes="${id}"]`),
					current = ta ? ta.value : nt.notes || '';
				state.sheet = null;
				if (linksInText(current).some((l) => l.wiki && l.target === node.dataset.v)) {
					drawLayer();
					notify(phrase('nv.ln.added'));
					return;
				}
				return runAction(
					ownerCall({
						__url: '/my-tasks/update',
						id: id,
						notes:
							current +
							(current && !/\n$/.test(current) ? '\n' : '') +
							'[[' +
							node.dataset.v +
							']]',
					}),
					phrase('nv.ln.added'),
				);
			}
			case 'pnew':
				state.sheet = { kind: 'project', id: '', name: '', color: PALETTE[5] };
				drawLayer();
				setTimeout(() => {
					const one = state.root.querySelector('#nvPName');
					if (one) one.focus();
				}, 0);
				return;
			case 'pmenu':
				state.sheet = { kind: 'pmenu', id: id };
				return drawLayer();
			case 'pedit': {
				const pr = projectById(id);
				state.sheet = { kind: 'project', id: id, name: pr.name, color: pr.color };
				return drawLayer();
			}
			case 'pcol':
				state.sheet.name = state.root.querySelector('#nvPName').value;
				state.sheet.color = node.dataset.v;
				return drawLayer();
			case 'pdel': {
				state.sheet = null;
				if (state.view === `proj:${id}`) state.view = 'all';
				return deferWithUndo(`p:${id}`, phrase('nv.p.deleted'), () =>
					ownerCall({ __url: '/my-tasks/project/delete', id: id }),
				);
			}
			case 'pin': {
				if (node.dataset.v === 'proj') {
					const pp = projectById(id);
					return runAction(
						ownerCall({ __url: '/my-tasks/project', id: id, pinned: !pp.pinned }),
						'',
					);
				}
				const P = pinnedLists('who'),
					one = P.indexOf(id);
				if (one >= 0) P.splice(one, 1);
				else P.push(id);
				writeStored('pins.who', JSON.stringify(P));
				draw();
				return;
			}
		}
	}
	// Today's rhythm: the star, overdue choices, settling a stuck task, the strip and suggestions.
	async function rhythmActions(a, id, node, entry, b) {
		switch (a) {
			case 'star': {
				const sk = entry && entry.raw;
				if (!sk) return;
				if (isStarred(entry))
					return runAction(ownerCall({ __url: '/my-tasks/update', id: sk.id, star: false }), '');
				// The star counts for the day the task is on. Only a task with no date, or an overdue one, is moved to
				// today when starred.
				var bring = (!entry.date || entry.date < todayIso()) && !sk.repeat,
					sday = bring ? todayIso() : entry.date;
				// That day already has a star: move it to this task (Undo moves it back).
				const prevStars = starredOn(state.me, sday)
					.filter((x) => x.raw.id !== sk.id)
					.map((x) => x.raw.id);
				const sbody = { __url: '/my-tasks/update', id: sk.id, star: true };
				if (bring) sbody.date = todayIso();
				vibrate(10);
				const quiet = state.sheet && state.sheet.kind === 'morning';
				const starJob = Promise.all(
					prevStars.map((pid) => ownerCall({ __url: '/my-tasks/update', id: pid, star: false })),
				).then(() => ownerCall(sbody));
				const starMsg = prevStars.length
					? phrase('nv.pu.ok_star_moved', { t: entry.title })
					: bring && !quiet
						? phrase('nv.pu.ok_star_today', { t: entry.title })
						: '';
				return runAction(
					starJob,
					starMsg,
					prevStars.length || bring
						? () =>
								Promise.all(
									[
										ownerCall(
											Object.assign(
												{ __url: '/my-tasks/update', id: sk.id, star: false },
												bring ? { date: sk.date, time: sk.time } : {},
											),
										),
									].concat(
										prevStars.map((pid) =>
											ownerCall({ __url: '/my-tasks/update', id: pid, star: true }),
										),
									),
								)
						: null,
				);
			}
			case 'tri-move':
				if (entry && entry.raw.repeat) {
					const mt = entry.raw,
						md0 = entry.over
							? todayIso()
							: shiftDays(entry.occ && entry.occ > todayIso() ? entry.occ : todayIso(), 1);
					state.sheet = {
						kind: 'date',
						id: id,
						once: true,
						d: { date: md0, time: mt.time || '', vm: md0.slice(0, 7) },
					};
					return drawLayer();
				}
				if (entry && !entry.appt && (entry.raw.moves || 0) >= 2) {
					state.sheet = { kind: 'stuck', id: id };
					return drawLayer();
				}
				return performAction('pick-date', id, node);
			case 'tri-skip': {
				// Skip is an intentional "not this time". The repeat moves on to its next time; the skipped time counts as
				// handled for the clean day but never as done, so it lights no flame.
				var sr = ownerRef(id),
					st1 = entry.raw,
					sday = sr.date || entry.occ || todayIso(),
					skd = Object.assign({}, st1.skip_dates || {});
				skd[sday] = 1;
				let s0 = st1.date || todayIso(),
					nx1 = nextOccurrence(st1.repeat, s0, shiftDays(sday < todayIso() ? todayIso() : sday, 1));
				for (let sg1 = 0; nx1 && skd[nx1] && sg1 < 50; sg1++)
					nx1 = nextOccurrence(st1.repeat, s0, shiftDays(nx1, 1));
				return runAction(
					ownerCall({ __url: '/my-tasks/update', id: st1.id, skip_dates: skd }),
					nx1
						? phrase('nv.pu.ok_skip_next', { d: dayTitle(nx1).toLowerCase() })
						: phrase('nv.pu.ok_skip'),
					() =>
						ownerCall({ __url: '/my-tasks/update', id: st1.id, skip_dates: st1.skip_dates || {} }),
				);
			}
			case 'stk-today': {
				const s1 = entry.raw,
					slot = pulseNow().star.length < STARS_PER_DAY;
				state.sheet = null;
				return runAction(
					ownerCall({
						__url: '/my-tasks/update',
						id: s1.id,
						date: todayIso(),
						star: slot || !!s1.star,
					}),
					phrase(slot ? 'nv.pu.ok_stuck_star' : 'nv.pu.ok_stuck_today'),
					() => ownerCall({ __url: '/my-tasks/update', id: s1.id, date: s1.date, star: !!s1.star }),
				);
			}
			case 'stk-split': {
				const s2 = entry.raw;
				state.sheet = null;
				await runAction(ownerCall({ __url: '/my-tasks/update', id: s2.id, date: todayIso() }), '');
				showDetail(`m:${s2.id}`);
				setTimeout(() => {
					const si = state && state.root.querySelector(`[data-msubadd="${s2.id}"] input`);
					if (si) si.focus();
				}, 60);
				notify(phrase('nv.pu.ok_split'));
				return;
			}
			case 'stk-del':
				return performAction('m-del', id, node);
			case 'stk-move':
				return performAction('pick-date', id, node);
			case 'pu-clean':
				state.sheet = { kind: 'clean' };
				return drawLayer();
			case 'pu-today':
				return openList('today');
			case 'pu-habit':
				return openList('habit');
			case 'pu-star': {
				openList('today');
				const gs = shownRoot().querySelector('.nv-gstar');
				if (gs) gs.scrollIntoView({ behavior: 'smooth', block: 'center' });
				else notify(phrase('nv.pu.star_hint', { n: STARS_PER_DAY }));
				return;
			}
			case 'pmsg':
				state.pmsg = (state.pmsg || 0) + 1;
				return draw();
			case 'pmsgx':
				state.pmsgHide = true;
				writeStored('pmsgx', todayIso());
				notify(phrase('nv.h.hidden_today'));
				return draw();
			case 'sug': {
				const sg = (state.sugs || [])[Number(node.dataset.v)];
				if (!sg) return;
				state.sugDone = state.sugDone || {};
				state.sugDone[sg.t] = 1;
				await runAction(
					ownerCall({ __url: '/my-tasks', title: sg.t, date: sg.d, tags: sg.tags || [] }),
					phrase('nv.pu.ok_added', { t: sg.t }),
					null,
				);
				vibrate(10);
				popStarAt(phrase('nv.pu.sp_first'), 'excited');
				return;
			}
		}
	}
	// Date and repeat pickers.
	async function pickerActions(a, id, node, entry, b) {
		switch (a) {
			case 'plan-tom':
				state.sheet = null;
				state.celQ = [];
				showForm(null);
				state.form.date = shiftDays(todayIso(), 1);
				return drawLayer();
			case 'pick-date': {
				const tg = pickerValues(id),
					base = tg.date || todayIso();
				state.sheet = {
					kind: 'date',
					id: id,
					d: { date: tg.date, time: tg.time, vm: base.slice(0, 7) },
				};
				return drawLayer();
			}
			case 'pick-rep': {
				const tg2 = pickerValues(id),
					wd = new Date(`${tg2.date || todayIso()}T12:00:00`).getDay();
				state.sheet = {
					kind: 'rep',
					id: id,
					naota: tg2.naota,
					r: tg2.rule ? JSON.parse(JSON.stringify(tg2.rule)) : { unit: 'day', n: 1, days: [wd] },
				};
				return drawLayer();
			}
			case 'dp-set':
				state.sheet.d.date = node.dataset.v || null;
				if (!state.sheet.d.date) state.sheet.d.time = '';
				if (state.sheet.d.date) state.sheet.d.vm = state.sheet.d.date.slice(0, 7);
				return drawLayer();
			case 'dp-mon': {
				const x = new Date(`${state.sheet.d.vm}-15T12:00:00`);
				x.setMonth(x.getMonth() + Number(node.dataset.v));
				state.sheet.d.vm = isoDate(x).slice(0, 7);
				return drawLayer();
			}
			case 'dp-clear':
				return applyChoice(state.sheet.id, { date: null, time: '' });
			case 'dp-ok':
				return applyChoice(state.sheet.id, { date: state.sheet.d.date, time: state.sheet.d.time });
			case 'rp-day': {
				const dd = Number(node.dataset.v),
					rr = state.sheet.r;
				rr.days = rr.days || [];
				const prop = rr.days.indexOf(dd);
				if (prop >= 0) {
					if (rr.days.length > 1) rr.days.splice(prop, 1);
				} else rr.days.push(dd);
				return drawLayer();
			}
			case 'rp-clear':
				return applyChoice(state.sheet.id, { rule: null });
			case 'rp-ok': {
				const rr2 = state.sheet.r;
				if (rr2.unit !== 'week') delete rr2.days;
				return applyChoice(state.sheet.id, { rule: rr2 });
			}
		}
	}
	function flipRepeat(rec, on) {
		const b = activeBrain();
		if (rec.src === 'reminder')
			return sendForm('/reminders/pause', { brain: b, id: rec.ref, paused: on ? '0' : '1' });
		if (rec.src === 'loop') return sendForm('/loops/toggle', { brain: b, slug: rec.ref });
		return sendJson('/watch/action', { id: rec.ref, action: on ? 'resume' : 'pause', brain: b });
	}
	// "Give to Naota": a task with a date becomes a reminder that does it, one without a date becomes a Kanban
	// job, and the owner's copy is removed.
	async function handToNaota(entry) {
		const todo = entry.raw;
		state.sheet = null;
		state.sel = null;
		const rec =
			todo.date || todo.repeat
				? await makeReminder(
						todo.title + (todo.notes ? `\n${todo.notes}` : ''),
						'do',
						todo.date,
						todo.time,
						todo.repeat,
					)
				: await sendForm('/kanban/task', {
						brain: activeBrain(),
						title: todo.title.slice(0, 120),
						intent: todo.title + (todo.notes ? `\n${todo.notes}` : ''),
						priority: 2,
					});
		if (!rec || rec.ok === false) {
			if (rec) notify(rec.error || phrase('nv.err.generic'));
			return;
		}
		const del = await ownerCall({ __url: '/my-tasks/delete', id: todo.id, handoff: true });
		await refreshData();
		draw();
		notify(phrase('nv.ok.tonaota'), () => {
			const cancel =
				todo.date || todo.repeat
					? sendForm('/reminders/delete', { brain: activeBrain(), id: rec.id })
					: sendForm('/kanban/task/delete', { brain: activeBrain(), id: rec.id });
			Promise.all([cancel, ownerCall({ __url: '/my-tasks/restore', task: del.task })])
				.then(refreshData)
				.then(draw);
		});
	}
	// "Do it myself": the Naota job turns into the owner's task (same title and date) and the job is cancelled
	// once the undo window has passed.
	async function takeBack(entry) {
		state.sheet = null;
		state.sel = null;
		const raw = entry.raw || {},
			ts =
				entry.src === 'reminder' ? dateTimeOf(raw.due_at) : { date: entry.date, time: entry.time };
		const rec = await ownerCall({
			__url: '/my-tasks',
			title: entry.desc && entry.desc.length < 300 ? entry.desc : entry.title,
			date: ts.date || null,
			time: ts.time || '',
			from_naota: true,
		});
		if (!rec || rec.ok === false) {
			notify((rec && rec.error) || phrase('nv.err.generic'));
			return;
		}
		const b = activeBrain();
		deferWithUndo(entry.id, phrase('nv.ok.tome'), () =>
			entry.src === 'kanban'
				? sendForm('/kanban/task/cancel', { brain: b, id: entry.ref })
				: sendForm('/reminders/cancel', { brain: b, id: entry.ref }),
		);
		const todo = document.querySelector('.nv-toast .nv-undo');
		if (todo) {
			const prevUndo = todo.onclick;
			todo.onclick = () => {
				prevUndo();
				ownerCall({ __url: '/my-tasks/delete', id: rec.task.id }).then(refreshData).then(draw);
			};
		}
	}

	// Today's rhythm: strip, rewards, clean days.
	function pulseNow() {
		return dayPulse(state.me, state.my, todayIso());
	}
	function overdueCleared() {
		return (
			Number((state.my && state.my.clean && state.my.clean.over_clears) || 0) + (state.ovAdd || 0)
		);
	}
	function shownRoot() {
		return window.innerWidth <= 760
			? state.root.querySelector('.nv-phone')
			: state.root.querySelector('.nv-desk');
	}
	function openList(v) {
		if (window.innerWidth <= 760) {
			state.phone = { screen: 'list', list: v };
			state.view = v;
			draw();
			window.scrollTo(0, 0);
			return;
		}
		switchView(v);
	}
	function clipTitle(str) {
		str = String(str || '');
		return str.length > 36 ? `${str.slice(0, 34).replace(/\s+\S*$/, '')}...` : str;
	}
	function progressRing(pct) {
		const C = 2 * Math.PI * 9,
			from = state.ringAt == null ? pct : state.ringAt;
		return [
			`<svg class="nv-pring" viewBox="0 0 24 24" aria-hidden="true">`,
			`<circle cx="12" cy="12" r="9" class="rb"/>`,
			`<circle cx="12" cy="12" r="9" class="rf" transform="rotate(-90 12 12)" stroke-dasharray="`,
			`${C.toFixed(2)}" stroke-dashoffset="${(C * (1 - from)).toFixed(2)}" data-to="`,
			`${(C * (1 - pct)).toFixed(2)}" data-pct="${pct}"/></svg>`,
		].join('');
	}
	// Four tiles (clean days, priorities, today, habits) and what Naota says about the open list.
	function pulseCardHtml(v) {
		const pr = pulseNow(),
			count = pr.today.length,
			pct = count ? pr.todayDone / count : 0;
		const tile = (prop, className, icon, val, label, aria) =>
			[
				`<button type="button" class="nv-hs-t nv-put ${className}" data-act="pu-${prop}`,
				`" data-pk="${prop}" aria-label="${escapeHtml(aria)}">${icon}<b>${escapeHtml(val)}`,
				`</b><span>${escapeHtml(label)}</span></button>`,
			].join('');
		let markup = [
			`<div class="nv-pu"><div class="nv-hs nv-pus">`,
			`${tile('clean', pr.frozen ? 'i' : pr.clean ? 'f glow' : pr.cur ? 'f' : 'f off', pr.frozen ? iconSvg('snowflake') : FLAME_SVG, pr.cur, phrase(pr.frozen ? 'nv.pu.k_frozen' : 'nv.pu.k_clean'), phrase('nv.pu.k_clean_aria', { n: pr.cur }))}`,
			`${tile('star', pr.star.length ? `st${pr.starDone === pr.star.length ? ' full' : ''}` : 'st off', iconSvg('star'), pr.star.length ? `${pr.starDone}/${pr.star.length}` : '0', phrase(pr.star.length ? 'nv.pu.k_star' : 'nv.pu.k_star0'), phrase('nv.pu.k_star_aria', { a: pr.starDone, b: pr.star.length }))}`,
			`${tile('today', !count ? 'rg off' : pct === 1 ? 'rg ok' : 'rg', progressRing(pct), count ? `${pr.todayDone}/${count}` : '0', phrase('nv.d.today'), phrase('nv.pu.k_today_aria', { a: pr.todayDone, b: count }))}`,
			`${tile('habit', !pr.hN ? 'f off' : pr.hDue && pr.hDone === pr.hDue ? 'f glow' : pr.hDue ? 'f' : 'f off', FLAME_SVG, !pr.hN ? '0' : pr.hDue ? `${pr.hDone}/${pr.hDue}` : phrase('nv.h.rest_short'), phrase('nv.l.habit'), phrase('nv.pu.k_habit_aria', { a: pr.hDone, b: pr.hDue }))}</div>`,
		].join('');
		if (!state.pmsgHide) {
			const bucket = pulseText(v, pr),
				one = (state.pmsg || 0) % bucket.length;
			markup += [
				`<div class="nv-talk">${mascotStar(bucket[one].mood)}`,
				`<div class="nv-bub" aria-live="polite"><span class="nv-bubs">`,
				`${bucket.map((match, prop) => `<span class="nv-bubt${prop === one ? ' on' : ''}"${prop === one ? '' : ' aria-hidden="true"'}>${escapeHtml(match.tx)}</span>`).join('')}`,
				`</span>`,
				`${bucket.length > 1 ? `<button type="button" class="nv-bubn" data-act="pmsg" aria-label="${escapeHtml(phrase('nv.h.next_line'))}">${bucket.map((_, prop) => `<i${prop === one ? ' class="on"' : ''}></i>`).join('')}${iconSvg('chevron-right')}</button>` : ''}`,
				`</div><button type="button" class="nv-x nv-bubx" data-act="pmsgx" aria-label="`,
				`${escapeHtml(phrase('nv.h.hide_line'))}">${iconSvg('x')}</button></div>`,
			].join('');
		}
		return `${markup}</div>`;
	}
	// The star's line above each list, about that list and true to the current numbers.
	function pulseText(v, pr) {
		const bucket = [],
			add = (mood, key, vars) => {
				bucket.push({ mood: mood, tx: phrase(key, vars) });
			};
		if (pr.clean) add('love', 'nv.pu.say.clean', { n: pr.cur });
		if (v === 'over') {
			if (!pr.over.length) add('happy', 'nv.pu.say.over_none');
			else {
				add('curious', 'nv.pu.say.over', { n: pr.over.length });
				const mv = pr.over.find((one) => (one.raw.moves || 0) >= 2);
				if (mv) add('suspicious', 'nv.pu.say.stuck', { t: clipTitle(mv.title), n: mv.raw.moves });
			}
		} else if (v === 'week') {
			const W = visibleItems('week').filter(isPlainTask),
				grp = {};
			for (const one of W) {
				grp[one.date] = (grp[one.date] || 0) + 1;
			}
			const busy = Object.keys(grp).sort((a, b) => grp[b] - grp[a] || (a < b ? -1 : 1))[0];
			if (W.length)
				add('wink', 'nv.pu.say.week', {
					n: grp[shiftDays(todayIso(), 1)] || 0,
					d: dayTitle(busy),
					k: grp[busy],
				});
			else add('curious', 'nv.pu.say.week_none');
		} else if (v === 'nodate') {
			const nd = visibleItems('nodate').filter(isPlainTask).length;
			if (nd) add('curious', 'nv.pu.say.nodate', { n: nd });
			else add('happy', 'nv.pu.say.nodate_none');
		} else if (v === 'rep') {
			const R = state.me.recurring
				.filter((rec) => !rec.habit && rec.nextDate)
				.sort((a, b) =>
					a.nextDate + (a.time || '99') < b.nextDate + (b.time || '99') ? -1 : 1,
				)[0];
			if (R)
				add('wink', 'nv.pu.say.rep', {
					t: clipTitle(R.title),
					w: whenLabelFor(R.nextDate, R.time).toLowerCase(),
				});
		} else if (v === 'done') {
			const wk0 = shiftDays(todayIso(), -((new Date(`${todayIso()}T12:00:00`).getDay() + 6) % 7)),
				D = visibleItems('done').filter((one) => one.src === 'mine' && one.date >= wk0).length;
			add('happy', 'nv.pu.say.done_week', { n: D });
			const tot = Number((state.my && state.my.done_total) || 0),
				nextItem = TASK_MILESTONES.find((x) => x > tot);
			if (nextItem)
				add(nextItem - tot <= 3 ? 'gang' : 'excited', 'nv.pu.say.mile', {
					n: tot,
					left: nextItem - tot,
					m: nextItem,
				});
		} else {
			if (pr.frozen) add('suspicious', 'nv.pu.say.frozen', { n: pr.over.length });
			else if (pr.over.length) add('curious', 'nv.pu.say.over_first', { n: pr.over.length });
			if (pr.left && !pr.clean)
				add(pr.left <= 2 ? 'gang' : 'wink', 'nv.pu.say.left', { n: pr.left });
			const so = pr.star.filter((one) => !CLOSED[one.st]);
			if (so.length) add('excited', 'nv.pu.say.star_next', { t: clipTitle(so[0].title) });
			else if (!pr.star.length && pr.todayOpen.length)
				add('curious', 'nv.pu.say.star_none', { n: STARS_PER_DAY });
			if (!pr.today.length && !pr.over.length) add('curious', 'nv.pu.say.empty');
		}
		if (!bucket.length) add('happy', 'nv.pu.say.keep');
		return bucket;
	}
	// An empty list of the owner's: the star proposes a few tasks from what it knows (a tag with nothing open,
	// the next step of a series finished a week ago, an upcoming appointment). Nothing is created until the
	// owner taps one.
	function nextSteps(v) {
		const out = [],
			todays = todayIso(),
			I = state.me.items,
			open = I.filter((one) => isPlainTask(one) && !CLOSED[one.st]);
		const dayVal = v === 'week' ? shiftDays(todays, 1) : todays;
		let P = projectEntries().list.filter(
			(pr) => !open.some((one) => (one.tags || []).indexOf(pr.id) >= 0),
		);
		if (v.indexOf('proj:') === 0) P = P.filter((pr) => pr.id === v.slice(5));
		if (P.length)
			out.push({
				t: phrase('nv.pu.sug_next', { p: P[0].name }),
				why: phrase('nv.pu.sug_next_why', { p: P[0].name }),
				tags: [P[0].id],
				d: dayVal,
			});
		const now = Date.now() / 1000,
			wk = I.filter(
				(one) =>
					isPlainTask(one) &&
					one.st === 'done' &&
					one.doneAt &&
					Math.abs((now - one.doneAt) / 86400 - 7) < 1.5,
			)[0];
		if (wk) {
			const nt = String(wk.title).replace(/(\d+)(\D*)$/, (m0, num, rest) => Number(num) + 1 + rest);
			if (!open.some((one) => one.title === nt))
				out.push({
					t: nt,
					why: phrase(nt !== wk.title ? 'nv.pu.sug_series_why' : 'nv.pu.sug_again_why', {
						t: wk.title,
					}),
					tags: wk.tags || [],
					d: dayVal,
				});
		}
		const ap = I.filter(
			(one) =>
				one.appt && one.st !== 'done' && (one.date === todays || one.date === shiftDays(todays, 1)),
		).sort(compareByTime)[0];
		if (ap)
			out.push({
				t: phrase('nv.pu.sug_prep', { t: ap.title }),
				why: phrase('nv.pu.sug_prep_why', { d: dayTitle(ap.date).toLowerCase(), h: ap.time || '' }),
				tags: ap.tags || [],
				d: todays,
			});
		return out.filter((str) => !(state.sugDone || {})[str.t]).slice(0, 3);
	}
	function emptyOwnerHtml(v) {
		const nodate = v === 'nodate',
			G = nodate ? [] : nextSteps(v);
		state.sugs = G;
		let markup = [
			`<div class="nv-pue">${mascotStar(nodate ? 'happy' : 'curious')}<b>`,
			`${escapeHtml(phrase({ today: 'nv.pu.e_today', week: 'nv.pu.e_week', nodate: 'nv.pu.e_nodate', over: 'nv.pu.e_over' }[v] || 'nv.pu.e_all'))}`,
			`</b><span>${escapeHtml(phrase(nodate ? 'nv.pu.e_nodate_sub' : 'nv.pu.e_sub'))}</span>`,
		].join('');
		if (!nodate) {
			if (G.length)
				markup += [
					`<div class="nv-sugs"><div class="nv-cap">${escapeHtml(phrase('nv.pu.sug_cap'))}`,
					`</div>`,
					`${G.map((str, one) => `<button type="button" class="nv-sug" data-act="sug" data-v="${one}"><span class="nv-sugp">${iconSvg('plus')}</span><span class="nv-sugt"><b>${escapeHtml(str.t)}</b><small>${escapeHtml(str.why)}</small></span><span class="nv-sugg">${escapeHtml(phrase('nv.pu.sug_add'))}</span></button>`).join('')}</div>`,
				].join('');
			markup += [
				`<form class="nv-puq" data-puq="${escapeHtml(v)}"><input class="nv-inp" placeholder="`,
				`${escapeHtml(phrase('nv.pu.q_ph'))}" aria-label="${escapeHtml(phrase('nv.pu.q_ph'))}`,
				`" enterkeyhint="done"><button type="submit" class="nv-btn pri" aria-label="`,
				`${escapeHtml(phrase('nv.f.add_any'))}">${iconSvg('plus')}</button></form>`,
			].join('');
		}
		return `${markup}</div>`;
	}
	function cleanDayCard() {
		const pr = pulseNow();
		return [
			`<div class="nv-pok">${FLAME_SVG}<div><b>${escapeHtml(phrase('nv.pu.c_clean'))}</b>`,
			`<span>${escapeHtml(phrase('nv.pu.ok_today', { n: pr.cur }))}</span></div></div>`,
		].join('');
	}
	function overdueClearedCard() {
		return [
			`<div class="nv-pok">${iconSvg('trophy')}<div><b>`,
			`${escapeHtml(phrase('nv.pu.c_over'))}</b><span>`,
			`${escapeHtml(phrase('nv.pu.ok_over', { n: overdueCleared() }))}</span></div></div>`,
		].join('');
	}

	// Clean days sheet: the chain, today's state, the rules, four weeks of days and the badges.
	function cleanDaySheet() {
		let pr = pulseNow(),
			todays = todayIso(),
			markup = [
				`<div class="nv-sheet-b nv-cs"><div class="nv-stk `,
				`${pr.frozen ? 'frozen' : pr.cur ? 'lit' : ''}"><div class="nv-stk-top"><div>`,
				`<div class="nv-stk-n">${pr.cur}</div><div class="nv-stk-l">`,
				`${escapeHtml(phrase('nv.pu.cs_label'))}</div></div><span class="nv-stk-big">`,
				`${pr.frozen ? iconSvg('snowflake') : FLAME_SVG}</span></div></div>`,
			].join('');
		const stt = pr.frozen
			? phrase('nv.pu.cs_frozen', { n: pr.over.length })
			: pr.clean
				? phrase('nv.pu.cs_clean')
				: pr.left
					? phrase(pr.doneToday ? 'nv.pu.cs_left' : 'nv.pu.cs_left1', { n: pr.left })
					: phrase('nv.pu.cs_empty');
		markup += `<div class="nv-cst ${pr.frozen ? 'i' : pr.clean ? 'f' : ''}">${escapeHtml(stt)}</div>`;
		markup += [
			`<ul class="nv-csr"><li>${escapeHtml(phrase('nv.pu.r1'))}</li><li>`,
			`${escapeHtml(phrase('nv.pu.r2'))}</li><li>${escapeHtml(phrase('nv.pu.r3'))}</li><li>`,
			`${escapeHtml(phrase('nv.pu.r4'))}</li></ul>`,
		].join('');
		const mon = shiftDays(todays, -((new Date(`${todays}T12:00:00`).getDay() + 6) % 7) - 21);
		markup += [
			`<div class="nv-csg">`,
			`${[1, 2, 3, 4, 5, 6, 0].map((prop) => `<span class="w">${escapeHtml(phrase(WEEKDAY_KEYS[prop]))}</span>`).join('')}`,
		].join('');
		for (let one = 0; one < 28; one++) {
			const dayVal = shiftDays(mon, one),
				str =
					dayVal < todays
						? pr.days[dayVal] || 'e'
						: dayVal === todays
							? pr.clean
								? 'c'
								: 't'
							: 'f';
			const lab = phrase(
				{
					c: 'nv.pu.d_c',
					i: 'nv.pu.d_i',
					e: 'nv.pu.d_e',
					x: 'nv.pu.d_x',
					t: 'nv.pu.d_t',
					f: 'nv.pu.d_f',
				}[str],
			);
			markup += [
				`<span class="cd ${str}${dayVal === todays ? ' tdy' : ''}" role="img" aria-label="`,
				`${escapeHtml(`${compactDate(dayVal)}, ${lab}`)}" title="`,
				`${escapeHtml(`${compactDate(dayVal)}, ${lab}`)}">`,
				`${str === 'c' ? FLAME_SVG : str === 'i' ? iconSvg('snowflake') : escapeHtml(String(Number(dayVal.slice(8))))}</span>`,
			].join('');
		}
		markup += [
			`</div><div class="nv-csl"><span><i class="c"></i>${escapeHtml(phrase('nv.pu.d_c'))}`,
			`</span><span><i class="i"></i>${escapeHtml(phrase('nv.pu.d_i'))}</span><span>`,
			`<i class="e"></i>${escapeHtml(phrase('nv.pu.d_e'))}</span><span><i class="x"></i>`,
			`${escapeHtml(phrase('nv.pu.d_x'))}</span></div>`,
		].join('');
		const tot = Number((state.my && state.my.done_total) || 0),
			B = [
				[
					pr.best >= 7,
					'nv.pu.b7',
					pr.best >= 7 ? phrase('nv.pu.b_got') : phrase('nv.pu.b_best', { n: pr.best }),
				],
				[overdueCleared() > 0, 'nv.pu.bover', phrase('nv.pu.b_times', { n: overdueCleared() })],
				[
					tot >= 50,
					'nv.pu.b50',
					tot >= 50 ? phrase('nv.pu.b_got') : phrase('nv.pu.b_left', { n: 50 - tot }),
				],
				[pr.best >= 30, 'nv.pu.b30', phrase('nv.pu.b_best', { n: pr.best })],
			];
		markup += [
			`<div class="nv-cap">${escapeHtml(phrase('nv.pu.badges'))}</div><div class="nv-csb">`,
			`${B.map((b) => `<div class="bd${b[0] ? '' : ' lock'}">${iconSvg('trophy')}<span><b>${escapeHtml(phrase(b[1]))}</b><small>${escapeHtml(b[2])}</small></span></div>`).join('')}</div>`,
		].join('');
		return `${markup}</div>`;
	}
	// Morning prompt, on the first visit of the day to the owner's tab when there are tasks and no star yet:
	// choose the 3 that matter most.
	function morningPrompt(force) {
		if (!state || !state.me) return;
		const pr = pulseNow();
		if (
			!force &&
			(readStored('morning', '') === todayIso() ||
				!(pr.todayOpen.length + pr.over.length) ||
				pr.star.length)
		)
			return;
		state.sheet = { kind: 'morning' };
		drawLayer();
	}
	function morningSheetHtml() {
		// Only one-off tasks can be priorities; repeats and habits never hold a star.
		const pr = pulseNow(),
			C = pr.over
				.concat(pr.todayOpen)
				.concat(visibleItems('nodate').filter(isPlainTask).slice(0, 2))
				.filter((one) => !one.raw.repeat);
		return [
			`<div class="nv-sheet-b nv-morn"><div class="nv-talk">${mascotStar('excited')}`,
			`<div class="nv-bub">${escapeHtml(phrase('nv.pu.m_ask', { n: STARS_PER_DAY }))}</div>`,
			`</div><div class="nv-mcount">${iconSvg('star')}`,
			`${escapeHtml(phrase('nv.pu.m_count', { a: pr.star.length, b: STARS_PER_DAY }))}`,
			`</div>`,
			`${C.map((one) => {
				const on = isStarred(one),
					when = !one.date
						? phrase('nv.d.none')
						: one.over
							? phrase('nv.st.over', { d: compactDate(one.date) })
							: phrase('nv.d.today') + (one.time ? `, ${one.time}` : '');
				return `<div class="nv-mrow${on ? ' on' : ''}"><span class="nv-grow"><span class="nv-ti">${escapeHtml(one.title)}</span><span class="nv-nx">${escapeHtml(when)}</span></span>${starButtonHtml(one)}</div>`;
			}).join('')}`,
			`<div class="nv-acts end">`,
			`<button type="button" class="nv-btn pri" data-act="sheetclose">${iconSvg('sunrise')}`,
			`${escapeHtml(phrase('nv.pu.m_go'))}</button></div></div>`,
		].join('');
	}
	// A task moved for the third time: offer to settle it instead.
	function stuckSheetHtml(sheet) {
		const entry = findItem(sheet.id);
		if (!entry) return '';
		const b = (a, icon, key, className) =>
			[
				`<button type="button" class="nv-mi${className ? ` ${className}` : ''}" data-act="`,
				`${a}" data-id="${escapeHtml(entry.id)}">${iconSvg(icon)}${escapeHtml(phrase(key))}</button>`,
			].join('');
		return sheetShell(
			entry.title,
			[
				`<div class="nv-sheet-b"><div class="nv-talk nv-stuck">${mascotStar('suspicious')}`,
				`<div class="nv-bub">`,
				`${escapeHtml(phrase('nv.pu.stuck_q', { n: entry.raw.moves, k: entry.raw.moves + 1 }))}`,
				`</div></div>${b('stk-today', 'zap', 'nv.pu.stk_today')}`,
				`${b('stk-split', 'list-checks', 'nv.pu.stk_split')}`,
				`${b('stk-del', 'trash-2', 'nv.pu.stk_del', 'danger')}`,
				`${b('stk-move', 'calendar', 'nv.pu.stk_move')}</div>`,
			].join(''),
		);
	}
	// One celebration at a time: clean day, overdue cleared, or a milestone of finished tasks.
	function cheer(b0, t0) {
		if (!state || !state.me || state.tab !== 'me') return false;
		const a = pulseNow(),
			tot = Number((state.my && state.my.done_total) || 0),
			Q = [],
			cleared = b0.over.length > 0 && !a.over.length;
		if (cleared) {
			state.ovAdd = (state.ovAdd || 0) + 1;
			ownerCall({ __url: '/my-tasks/mark', kind: 'over_clear' });
		}
		if (a.clean && !b0.clean)
			Q.push({ kind: 'cel', type: 'clean', badge: cleared, thaw: b0.frozen });
		else if (cleared) Q.push({ kind: 'cel', type: 'over', thaw: b0.frozen });
		const mile = TASK_MILESTONES.find((x) => t0 < x && tot >= x);
		if (mile) Q.push({ kind: 'cel', type: 'mile', n: mile });
		if (!Q.length) return false;
		state.celQ = Q;
		setTimeout(nextCheer, 350);
		return true;
	}
	function nextCheer() {
		if (!state || !state.celQ || !state.celQ.length) return;
		state.sheet = state.celQ.shift();
		drawLayer();
		// While a celebration is up it owns the screen: no star pop or toast covering its buttons.
		const pp = document.querySelector('.nv-pop'),
			heading = document.querySelector('.nv-toast');
		if (pp) pp.hidden = true;
		if (heading) {
			heading.hidden = true;
			clearTimeout(toastTimer);
		}
		if (state.sheet.type !== 'over') confettiRain();
		playSound(state.sheet.thaw ? 'thaw' : 'cel');
		vibrate([12, 60, 18]);
	}
	function cheerHtml(sheet) {
		let pr = pulseNow(),
			body = '',
			btn = (a, key, className) =>
				[
					`<button type="button" class="nv-btn${className ? ` ${className}` : ''}" data-act="`,
					`${a}">${escapeHtml(phrase(key))}</button>`,
				].join('');
		if (sheet.type === 'clean')
			body = [
				`<span class="nv-celi f">${FLAME_SVG}</span><div class="nv-celn">${pr.cur}</div>`,
				`<div class="nv-cell">${escapeHtml(phrase('nv.pu.cs_label'))}</div><h3>`,
				`${escapeHtml(phrase('nv.pu.c_clean'))}</h3><p>`,
				`${escapeHtml(phrase(sheet.thaw ? 'nv.pu.c_clean_thaw' : 'nv.pu.c_clean_sub'))}</p>`,
				`${sheet.badge ? `<div class="nv-celb">${iconSvg('trophy')}${escapeHtml(phrase('nv.pu.c_badge', { n: overdueCleared() }))}</div>` : ''}`,
				`<div class="nv-acts col">${btn('plan-tom', 'nv.pu.c_plan', 'pri')}`,
				`${btn('sheetclose', 'nv.pu.c_later', 'ghost')}</div>`,
			].join('');
		else if (sheet.type === 'over')
			body = [
				`<span class="nv-celi tr">${iconSvg('trophy')}</span><h3>`,
				`${escapeHtml(phrase('nv.pu.c_over'))}</h3><p>`,
				`${escapeHtml(phrase('nv.pu.ok_over', { n: overdueCleared() }))}</p>`,
				`${sheet.thaw ? `<div class="nv-celb i">${iconSvg('snowflake')}${escapeHtml(phrase('nv.pu.c_thaw', { n: pr.cur }))}</div>` : ''}`,
				`${pr.todayOpen.length ? `<p>${escapeHtml(phrase('nv.pu.c_over_left', { n: pr.todayOpen.length }))}</p>` : ''}`,
				`<div class="nv-acts col">${btn('sheetclose', 'nv.pu.c_go', 'pri')}</div>`,
			].join('');
		else
			body = [
				`${mascotStar('love')}<h3>${escapeHtml(phrase('nv.pu.c_mile', { n: sheet.n }))}</h3>`,
				`<p>`,
				`${escapeHtml(phrase('nv.pu.c_mile_sub', { n: sheet.n, m: TASK_MILESTONES.find((x) => x > sheet.n) || sheet.n * 2 }))}`,
				`</p><div class="nv-celb">${iconSvg('trophy')}`,
				`${escapeHtml(phrase('nv.pu.c_mile_badge', { n: sheet.n }))}</div>`,
				`<div class="nv-acts col">${btn('sheetclose', 'nv.pu.c_yay', 'pri')}</div>`,
			].join('');
		return [
			`<div class="nv-sheet-scrim" data-act="sheetclose"></div>`,
			`<div class="nv-sheet nv-cel" role="dialog" aria-modal="true" aria-label="`,
			`${escapeHtml(phrase('nv.pu.c_aria'))}">${body}</div>`,
		].join('');
	}
	// Ticking one of the owner's tasks: the reward shows at once (sparks, short vibration, gold stars for a
	// priority), then the server is told.
	async function tickWithReward(entry, id, match, date, node) {
		let scope = (node && node.closest('.nv-desk, .nv-phone, .nv-layer')) || shownRoot(),
			cks = scope.querySelectorAll('.nv-ck'),
			box = null,
			star = isStarred(entry);
		for (let one = 0; one < cks.length; one++)
			if (cks[one].dataset.id === id) {
				box = cks[one];
				break;
			}
		if (box) {
			box.classList.add('on', 'pop');
			box.innerHTML = iconSvg('check');
			const rw = box.closest('.nv-rw');
			if (rw) {
				const rr = rw.querySelector('.nv-row');
				if (rr) rr.classList.add('done');
			}
			const bx = box.getBoundingClientRect();
			sparkBurst(bx.left + bx.width / 2, bx.top + bx.height / 2, star);
		}
		playSound(star ? 'star' : 'tick');
		vibrate(star ? [10, 40, 14] : 12);
		await new Promise((res) => {
			setTimeout(res, 450);
		});
		const rec = await runAction(
			ownerCall({ __url: '/my-tasks/check', id: match.id, date: date }),
			'',
			null,
		);
		if (!rec || rec.ok === false || !state) return rec;
		const p1 = pulseNow();
		notify(
			star
				? phrase('nv.pu.ok_star', { a: p1.starDone, b: p1.star.length })
				: phrase('nv.ok.done', { t: entry.title }),
			() => {
				ownerCall({ __url: '/my-tasks/uncheck', id: match.id, date: date })
					.then(refreshData)
					.then(draw);
			},
		);
		// Now and then a surprise (always on the first tick of a session): an unpredictable reward keeps ticking
		// fun.
		if (!state.lastCel && (!state.puTicked || Math.random() < 0.3)) {
			state.puTicked = true;
			const lines = [
				p1.left ? phrase('nv.pu.sp_left', { t: clipTitle(entry.title), n: p1.left }) : '',
				phrase('nv.pu.sp_count', { n: p1.doneToday }),
				entry.raw.moves || 0 ? phrase('nv.pu.sp_moved', { n: entry.raw.moves }) : '',
				entry.over ? phrase('nv.pu.sp_over') : '',
				star ? phrase('nv.pu.sp_star') : '',
				phrase('nv.pu.sp_step'),
			].filter(Boolean);
			setTimeout(
				() =>
					popStarAt(
						lines[Math.floor(Math.random() * lines.length)],
						['happy', 'excited', 'love', 'wink'][Math.floor(Math.random() * 4)],
					),
				150,
			);
		}
		return rec;
	}
	// Sounds. The owner wanted the tick and the ice-breaking to sound satisfying. The synth is in ui-sound.js,
	// switched on and off next to the light/dark toggle; nothing plays while it is off.
	function playSound(kind) {
		try {
			if (window.NaotaSound) window.NaotaSound.play(kind);
		} catch (evt) {
			/* silence is acceptable */
		}
	}
	// Effects; every one is skipped when the system asks for reduced motion.
	function reducedMotion() {
		return window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
	}
	function vibrate(pr) {
		try {
			if (navigator.vibrate) navigator.vibrate(pr);
		} catch (evt) {
			/* no vibration on desktop */
		}
	}
	function sparkBurst(x, y, star, className) {
		if (reducedMotion()) return;
		const count = className === 'ice' ? 12 : star ? 9 : 7;
		for (let one = 0; one < count; one++) {
			const str = document.createElement('span'),
				a = (Math.PI * 2 * one) / count + Math.random() * 0.5,
				rec = (star ? 40 : className === 'ice' ? 36 : 26) + Math.random() * 16;
			str.className = `nv-spark${star ? ' st' : ''}${className ? ` ${className}` : ''}`;
			str.style.left = `${x}px`;
			str.style.top = `${y}px`;
			str.style.setProperty('--dx', `${(Math.cos(a) * rec).toFixed(1)}px`);
			str.style.setProperty('--dy', `${(Math.sin(a) * rec).toFixed(1)}px`);
			if (star) str.innerHTML = iconSvg('star');
			document.body.appendChild(str);
			setTimeout(str.remove.bind(str), 760);
		}
	}
	function confettiRain() {
		if (reducedMotion()) return;
		const ch = document.createElement('canvas'),
			dpr = window.devicePixelRatio || 1;
		ch.className = 'nv-confetti';
		document.body.appendChild(ch);
		const W = (ch.width = innerWidth * dpr),
			H = (ch.height = innerHeight * dpr),
			ctx = ch.getContext('2d'),
			P = [],
			cols = ['#f97316', '#eab308', '#22c55e', '#3b82f6', '#ec4899', '#fccb1d'];
		for (let one = 0; one < 150; one++)
			P.push({
				x: W / 2 + (Math.random() - 0.5) * W * 0.25,
				y: H * 0.38,
				vx: (Math.random() - 0.5) * 17 * dpr,
				vy: (-Math.random() * 15 - 5) * dpr,
				s: (5 + Math.random() * 5) * dpr,
				r: Math.random() * 6,
				vr: (Math.random() - 0.5) * 0.35,
				c: cols[one % cols.length],
			});
		const t0 = performance.now();
		(function file(todo) {
			ctx.clearRect(0, 0, W, H);
			for (const searchText of P) {
				searchText.vy += 0.42 * dpr;
				searchText.x += searchText.vx;
				searchText.y += searchText.vy;
				searchText.vx *= 0.985;
				searchText.r += searchText.vr;
				ctx.save();
				ctx.translate(searchText.x, searchText.y);
				ctx.rotate(searchText.r);
				ctx.fillStyle = searchText.c;
				ctx.fillRect(-searchText.s / 2, -searchText.s / 4, searchText.s, searchText.s / 2);
				ctx.restore();
			}
			if (todo - t0 < 2400) requestAnimationFrame(file);
			else ch.remove();
		})(t0);
	}
	let popTimer = null;
	function popStarAt(text, mood) {
		let node = document.querySelector('.nv-pop');
		if (!node) {
			node = document.createElement('div');
			node.className = 'nv-pop nv-root';
			node.setAttribute('aria-live', 'polite');
			document.body.appendChild(node);
		}
		node.innerHTML = `${mascotStar(mood || 'excited')}<div class="nv-popb">${escapeHtml(text)}</div>`;
		node.hidden = false;
		node.classList.remove('in');
		void node.offsetWidth;
		node.classList.add('in');
		clearTimeout(popTimer);
		popTimer = setTimeout(() => {
			node.hidden = true;
		}, 3600);
	}
	function shakeEl(prop) {
		for (const todo of state.root.querySelectorAll(`[data-pk="${prop}"]`)) {
			todo.classList.remove('shake');
			void todo.offsetWidth;
			todo.classList.add('shake');
		}
	}
	// After each draw the today ring fills from its previous value and any tile whose number changed bumps
	// briefly.
	function animatePulse() {
		const rf = state.root.querySelectorAll('.nv-pring .rf');
		if (rf.length) {
			requestAnimationFrame(() => {
				requestAnimationFrame(() => {
					for (const ch of rf) {
						ch.setAttribute('stroke-dashoffset', ch.getAttribute('data-to'));
					}
				});
			});
			state.ringAt = Number(rf[0].getAttribute('data-pct'));
		}
		const prev = state.puPrev || {},
			next = {};
		for (const todo of state.root.querySelectorAll('.nv-put')) {
			let prop = todo.dataset.pk,
				v = `${todo.querySelector('b').textContent}|${todo.className.replace(/\s*(bump|shake)/g, '')}`;
			if (prev[prop] != null && prev[prop] !== v) todo.classList.add('bump');
			next[prop] = v;
		}
		state.puPrev = next;
	}

	// Drawing and events.
	function drawLayer() {
		const bucket = state.root.querySelector('.nv-layer');
		const entry = state.sel && window.innerWidth > 760 ? findItem(state.sel) : null;
		bucket.innerHTML =
			(state.layer === 'form' ? addFormHtml() : entry ? drawerPaneHtml(entry) : '') +
			sheetBodyHtml();
		const te = bucket.querySelector('.nv-titleed');
		if (te) fitTextarea(te);
	}
	function fitTextarea(node) {
		node.style.height = 'auto';
		node.style.height = `${node.scrollHeight}px`;
	}
	function draw() {
		if (!state || !state.ai) return;
		const phone = phoneLayout();
		if (phone) {
			resetDesktop();
			drawPhone();
		} else {
			drawDesktop();
			resetPhone();
		}
		drawLayer();
		animatePulse();
		state.phoneDrawn = phone;
		state.touched = false;
	}
	// The window crossed the width where layouts switch, so the layout now visible has never been drawn.
	function handleResize() {
		fitSideColumn();
		if (state && state.ai && state.phoneDrawn !== undefined && state.phoneDrawn !== phoneLayout())
			draw();
	}
	function noteTouched() {
		if (state) state.touched = true;
	}
	function switchView(v) {
		state.view = v;
		state.sel = null;
		writeStored(`view.${state.tab}`, v);
		draw();
	}
	function switchTab(tab) {
		state.tab = tab;
		writeStored('tab', tab);
		state.view = readStored(`view.${tab}`, 'today');
		if (
			state.view !== 'stats' &&
			!activeLists().some((bucket) => bucket[0] === state.view) &&
			state.view.indexOf(tab === 'me' ? 'proj:' : 'who:') !== 0
		)
			state.view = 'today';
		state.sel = null;
		state.phone = { screen: 'home' };
		draw();
		if (tab === 'me') morningPrompt(false);
	}
	function showDetail(oid) {
		if (window.innerWidth <= 760) {
			state.phone = {
				screen: 'detail',
				id: oid,
				from: state.phone.screen === 'list' ? state.phone.list : '',
			};
			draw();
			window.scrollTo(0, 0);
		} else {
			state.sel = oid;
			draw();
		}
	}

	function handleClick(evt) {
		const todo = evt.target;
		const a = todo.closest('[data-act]');
		if (a && state.root.contains(a)) {
			const act_ = a.dataset.act,
				id = a.dataset.id;
			if (act_ === 'close') {
				state.sel = null;
				state.layer = null;
				state.form = null;
				drawLayer();
				return;
			}
			if (act_ === 'sheetclose') {
				if (state.sheet && state.sheet.kind === 'cel' && state.celQ && state.celQ.length) {
					nextCheer();
					return;
				}
				if (state.sheet && state.sheet.kind === 'morning') writeStored('morning', todayIso());
				state.sheet = null;
				drawLayer();
				return;
			}
			if (act_ === 'menu') {
				state.sheet = { kind: 'menu', id: id };
				drawLayer();
				return;
			}
			if (act_ === 'fold') {
				state.showDone = !state.showDone;
				draw();
				return;
			}
			if (act_ === 'tab') {
				switchTab(a.dataset.v);
				return;
			}
			if (act_ === 'morewho' || act_ === 'moreproj') {
				const prop = act_ === 'morewho' ? 'moreWho' : 'moreProj';
				state[prop] = !state[prop];
				writeStored(prop, state[prop] ? '1' : '');
				draw();
				return;
			}
			if (act_ === 'fset') {
				saveFormDraft();
				state.form[a.dataset.k] = a.dataset.v;
				if (a.dataset.k === 'kind' && a.dataset.v === 'appt') {
					state.form.who = 'me';
					if (!state.form.date) state.form.date = todayIso();
					if (!state.form.time)
						state.form.time = fromMinutes(
							Math.ceil((toMinutes(clockOf(new Date())) + 30) / 30) * 30,
						);
				}
				if (
					a.dataset.k === 'who' &&
					a.dataset.v === 'me' &&
					state.form.rule &&
					(state.form.rule.unit === 'min' || state.form.rule.unit === 'hour')
				)
					state.form.rule = null;
				drawLayer();
				return;
			}
			if (act_ === 'new') {
				showForm(null);
				return;
			}
			if (act_ === 'st-range') {
				if (window.NaotaTaskStats) window.NaotaTaskStats.openRange(a, statsContext());
				return;
			}
			if (act_ === 'st-mins') {
				if (window.NaotaTaskStats) window.NaotaTaskStats.toggleMinutes(statsContext());
				return;
			}
			if (act_ === 'st-give') {
				const gi = findItem(id);
				if (gi) {
					handToNaota(gi).then(() => {
						if (window.NaotaTaskStats) window.NaotaTaskStats.refresh();
						draw();
					});
				}
				return;
			}
			if (act_ === 'pick-date' || act_ === 'pick-rep') {
				if (id === 'new') saveFormDraft();
			}
			performAction(act_, id, a);
			return;
		}
		const v = todo.closest('[data-view]');
		if (v) {
			switchView(v.dataset.view);
			return;
		}
		const pl = todo.closest('[data-pl]');
		if (pl) {
			state.phone = { screen: 'list', list: pl.dataset.pl };
			state.view = pl.dataset.pl;
			draw();
			window.scrollTo(0, 0);
			return;
		}
		const pb = todo.closest('[data-pback]');
		if (pb) {
			state.phone =
				state.phone.screen === 'detail' && state.phone.from
					? { screen: 'list', list: state.phone.from }
					: { screen: 'home' };
			draw();
			return;
		}
		const opt = todo.closest('[data-open]');
		if (opt) {
			const oid = opt.dataset.open;
			if (findItem(oid)) showDetail(oid);
		}
	}
	async function handleChange(evt) {
		const node = evt.target;
		if (!state.root.contains(node)) return;
		if (node.dataset.adur) {
			const at1 = state.my.tasks.find((x) => x.id === node.dataset.adur);
			return runAction(
				ownerCall({
					__url: '/my-tasks/update',
					id: at1.id,
					end: fromMinutes(toMinutes(at1.time) + Number(node.value)),
				}),
				phrase('nv.saved'),
			);
		}
		if (node.dataset.arem)
			return runAction(
				ownerCall({ __url: '/my-tasks/update', id: node.dataset.arem, remind: node.value }),
				phrase('nv.saved'),
			);
		if (node.dataset.aloc)
			return runAction(
				ownerCall({
					__url: '/my-tasks/update',
					id: node.dataset.aloc,
					location: node.value.trim(),
				}),
				phrase('nv.saved'),
			);
		if (node.dataset.hrem || node.dataset.hat) {
			const ht = state.my.tasks.find((x) => x.id === (node.dataset.hrem || node.dataset.hat));
			if (!ht) return;
			const nh = Object.assign(
				{},
				ht.habit,
				node.dataset.hrem ? { remind: node.value } : { at: node.value },
			);
			return runAction(
				ownerCall({ __url: '/my-tasks/update', id: ht.id, habit: nh }),
				nh.remind === 'off'
					? phrase('nv.h.r_off_ok')
					: nh.remind === 'auto'
						? phrase('nv.h.r_auto_ok')
						: phrase('nv.h.r_time_ok', { t: nh.at || '21:00' }),
			);
		}
		if (node.dataset.dp === 'time') {
			state.sheet.d.time = node.value;
			return;
		}
		if (node.dataset.dp === 'other') {
			if (node.value) {
				state.sheet.d.time = node.value;
				drawLayer();
			}
			return;
		}
		if (node.dataset.rp === 'unit') {
			state.sheet.r.unit = node.value;
			if (node.value === 'week' && !(state.sheet.r.days || []).length)
				state.sheet.r.days = [new Date().getDay()];
			drawLayer();
			return;
		}
		if (node.dataset.rp === 'n') {
			state.sheet.r.n = Math.max(1, Math.min(365, Number(node.value) || 1));
			return;
		}
		if (node.dataset.nfile) {
			const fl = Array.prototype.slice.call(node.files || []);
			node.value = '';
			return uploadNotes(node.dataset.nfile, fl);
		}
		if (node.dataset.subt) {
			const todo = ownerTask(node.dataset.subt);
			if (!todo) return;
			const prop = Number(node.dataset.v),
				textValue = node.value.trim();
			// A subtask whose name is cleared is deleted.
			const subs = (todo.subs || [])
				.map((x, one) =>
					one === prop ? { t: textValue, done: !!x.done } : { t: x.t, done: !!x.done },
				)
				.filter((x) => x.t);
			return runAction(ownerCall({ __url: '/my-tasks/update', id: todo.id, subs: subs }), '');
		}
		if (node.dataset.mtitle) {
			const v = node.value.trim();
			if (v)
				return runAction(
					ownerCall({ __url: '/my-tasks/update', id: node.dataset.mtitle, title: v }),
					phrase('nv.saved'),
				);
			return;
		}
		if (node.dataset.mnotes)
			return runAction(
				ownerCall({ __url: '/my-tasks/update', id: node.dataset.mnotes, notes: node.value }),
				phrase('nv.saved'),
			);
	}
	async function handleSubmit(evt) {
		const file = evt.target;
		if (!state.root.contains(file)) return;
		evt.preventDefault();
		const b = activeBrain();
		if (file.dataset.form) return sendAddForm();
		if (file.dataset.puq) {
			const qi = file.querySelector('input'),
				qt = qi.value.trim();
			if (!qt) {
				qi.focus();
				return;
			}
			const qv = file.dataset.puq,
				qd = qv === 'nodate' ? null : qv === 'week' ? shiftDays(todayIso(), 1) : todayIso();
			await runAction(
				ownerCall({
					__url: '/my-tasks',
					title: qt,
					date: qd,
					tags: qv.indexOf('proj:') === 0 ? [qv.slice(5)] : [],
				}),
				phrase('nv.f.added'),
			);
			vibrate(10);
			popStarAt(phrase('nv.pu.sp_first'), 'excited');
			return;
		}
		if (file.dataset.stmins && window.NaotaTaskStats)
			return window.NaotaTaskStats.saveMinutes(file, statsContext());
		if (file.dataset.pform) {
			const name = state.root.querySelector('#nvPName').value.trim();
			if (!name) return;
			const sheet = state.sheet;
			state.sheet = null;
			return runAction(
				ownerCall({
					__url: '/my-tasks/project',
					id: sheet.id || undefined,
					name: name,
					color: sheet.color,
				}),
				sheet.id ? phrase('nv.saved') : phrase('nv.p.created'),
			);
		}
		if (file.dataset.tagnew) {
			const tn = file.querySelector('input').value.trim();
			if (!tn) return;
			const tid = file.dataset.tagnew,
				cr = await ownerCall({ __url: '/my-tasks/project', name: tn, color: unusedColor() });
			if (!cr || cr.ok === false) {
				notify((cr && cr.error) || phrase('nv.err.generic'));
				return;
			}
			if (tid === 'new') {
				state.form.tags = (state.form.tags || []).concat([cr.project.id]);
				await refreshData();
				drawLayer();
			} else {
				const tk = ownerTask(tid);
				await runAction(
					ownerCall({
						__url: '/my-tasks/update',
						id: tid,
						tags: tagList(tk || {}).concat([cr.project.id]),
					}),
					phrase('nv.p.created'),
				);
			}
			const ni = state.root.querySelector('[data-tagnew] input');
			if (ni) ni.focus();
			return;
		}
		if (file.dataset.msubadd) {
			const inp = file.querySelector('input'),
				textValue = inp.value.trim();
			if (!textValue) return;
			const todo = state.my.tasks.find((x) => x.id === file.dataset.msubadd);
			if (!todo) return;
			await runAction(
				ownerCall({
					__url: '/my-tasks/update',
					id: todo.id,
					subs: (todo.subs || []).concat([{ t: textValue, done: false }]),
				}),
				'',
			);
			const again = state.root.querySelector(`[data-msubadd="${todo.id}"] input`);
			if (again) again.focus();
			return;
		}
		if (file.dataset.answer) {
			const entry = findItem(file.dataset.answer);
			return runAction(
				sendForm('/kanban/task/answer', {
					brain: b,
					id: entry.ref,
					answer: file.querySelector('textarea').value,
				}),
				phrase('nv.ok.sent'),
			);
		}
		if (file.dataset.follow) {
			const other = findItem(file.dataset.follow);
			return runAction(
				sendForm('/kanban/task/followup', {
					brain: b,
					id: other.ref,
					text: file.querySelector('textarea').value,
				}),
				phrase('nv.ok.sent'),
			);
		}
	}
	function handleKey(evt) {
		if (!state) return;
		if (evt.key === 'Escape' && (state.sel || state.layer || state.sheet)) {
			state.sel = null;
			state.layer = null;
			state.sheet = null;
			drawLayer();
			return;
		}
		const ch =
			evt.target.closest && evt.target.closest('.nv-root [role=checkbox], .nv-root .nv-subb');
		if (ch && (evt.key === 'Enter' || evt.key === ' ')) {
			evt.preventDefault();
			ch.click();
		}
		if (evt.key === 'Enter' && evt.target.dataset && evt.target.dataset.subt) {
			evt.preventDefault();
			evt.target.blur();
		}
	}
	function handleInput(evt) {
		if (evt.target.classList && evt.target.classList.contains('nv-titleed'))
			fitTextarea(evt.target);
		if (
			evt.target.dataset &&
			evt.target.dataset.nlq != null &&
			state.sheet &&
			state.sheet.kind === 'note'
		) {
			const q2 = evt.target.value.trim();
			state.sheet.q = q2;
			state.sheet.res = null;
			const box = state.root.querySelector('.nv-nlres');
			if (box) box.innerHTML = noteHits(state.sheet);
			clearTimeout(state.nlT);
			if (q2) state.nlT = setTimeout(() => findNotes(state.sheet.id, q2), 250);
		}
	}
	// Pasting or dropping files into a task's notes uploads them and links them, like the chat box does.
	function handlePaste(evt) {
		const ta = evt.target && evt.target.dataset && evt.target.dataset.mnotes ? evt.target : null;
		if (!ta) return;
		const dt = evt.clipboardData || evt.dataTransfer,
			files = dt && dt.files ? Array.prototype.slice.call(dt.files) : [];
		if (!files.length) return;
		evt.preventDefault();
		uploadNotes(ta.dataset.mnotes, files);
	}
	// Drag a tag in the side column to reorder it (on a phone: Move up/down in its menu).
	function handleDrag(evt) {
		const row_ = evt.target.closest && evt.target.closest('[data-tagdrag]');
		if (evt.type === 'dragstart') {
			if (!row_) return;
			state.drag = row_.dataset.tagdrag;
			evt.dataTransfer.effectAllowed = 'move';
			try {
				evt.dataTransfer.setData('text/plain', state.drag);
			} catch (x) {
				/* older browsers */
			}
			return;
		}
		if (!state.drag) return;
		for (const x of state.root.querySelectorAll('.nv-lirow.drop')) {
			x.classList.remove('drop');
		}
		if (evt.type === 'dragend') {
			state.drag = null;
			return;
		}
		if (!row_) return;
		evt.preventDefault();
		if (evt.type === 'dragover') {
			row_.classList.add('drop');
			return;
		}
		const from = state.drag,
			to = row_.dataset.tagdrag;
		state.drag = null;
		if (from === to) return;
		const ids = projectEntries().list.map((x) => x.id);
		ids.splice(ids.indexOf(to), 0, ids.splice(ids.indexOf(from), 1)[0]);
		sortTags(ids);
	}

	async function mountPage(node) {
		if (state) unmountPage();
		const tab = 'ai'; // the page always opens on Naota's tab; each tab still remembers its own list
		state = {
			root: node,
			tab: tab,
			view: readStored(`view.${tab}`, 'today'),
			q: '',
			sel: null,
			layer: null,
			sheet: null,
			form: null,
			hidden: {},
			showDone: false,
			hmsgHide: readStored('hmsgx', '') === isoDate(new Date()),
			pmsgHide: readStored('pmsgx', '') === isoDate(new Date()),
			moreWho: readStored('moreWho', '') === '1',
			moreProj: readStored('moreProj', '') === '1',
			phone: { screen: 'home' },
			agents: null,
			ai: null,
			me: null,
			my: null,
			subOpen: {},
		};
		const legacy = readStored('view', ''); // the old Scheduled link stores "rep" for Naota's tab
		if (legacy) {
			try {
				localStorage.removeItem(`${STORAGE_PREFIX}view`);
			} catch (failure) {
				/* nothing to clean up */
			}
			if (legacy === 'rep') {
				state.tab = 'ai';
				state.view = 'rep';
			}
		}
		node.classList.add('nv-root');
		node.innerHTML = [
			`<div class="nv-desk"><nav class="nv-side" aria-label="`,
			`${escapeHtml(phrase('nv.title'))}"></nav><section class="nv-main">`,
			`<div class="nv-top"></div><div class="nv-search">${iconSvg('search')}`,
			`<input type="search" id="nvQ" autocomplete="off" placeholder="`,
			`${escapeHtml(phrase('nv.search_ph'))}" aria-label="`,
			`${escapeHtml(phrase('nv.search_ph'))}"></div><div class="nv-askbox"></div>`,
			`<div class="nv-view"><div class="nv-empty">${escapeHtml(phrase('common.loading'))}`,
			`</div></div></section></div><div class="nv-phone"><div class="nv-ptabs"></div>`,
			`<div class="nv-pbody"></div></div>`,
			`<button type="button" class="nv-fab" data-act="new" aria-label="`,
			`${escapeHtml(phrase('nv.f.add_any'))}" title="${escapeHtml(phrase('nv.f.add_any'))}`,
			`">${iconSvg('plus')}</button><div class="nv-layer"></div>`,
		].join('');
		node.addEventListener('click', handleClick);
		node.addEventListener('change', handleChange);
		node.addEventListener('submit', handleSubmit);
		node.addEventListener('input', handleInput);
		for (const prop of ['dragstart', 'dragover', 'drop', 'dragend']) {
			node.addEventListener(prop, handleDrag);
		}
		node.addEventListener('paste', handlePaste);
		node.addEventListener('drop', handlePaste);
		// Any user action inside the page forces the next draw to write in full (see patchHtml).
		for (const prop of [
			'click',
			'change',
			'submit',
			'input',
			'keydown',
			'dragstart',
			'drop',
			'paste',
		]) {
			node.addEventListener(prop, noteTouched, true);
		}
		document.addEventListener('keydown', handleKey);
		window.addEventListener('resize', handleResize);
		document.addEventListener('scroll', fitSideColumn, { passive: true, capture: true }); // the page scrolls inside #cviewBody
		// The list follows the search box a short moment after the last key rather than on each key (2026-11-13):
		// redrawing a long list per key made the next letter show up late. The delay is short enough to feel
		// instant.
		node.querySelector('#nvQ').addEventListener('input', (evt) => {
			state.q = evt.target.value;
			clearTimeout(state.qT);
			state.qT = setTimeout(() => {
				if (state && state.root === node)
					patchHtml(state.root.querySelector('.nv-view'), listViewHtml(state.view));
			}, SEARCH_DELAY_MS);
		});
		const fixView = () => {
			if (
				state.view !== 'stats' &&
				!activeLists().some((bucket) => bucket[0] === state.view) &&
				state.view.indexOf(state.tab === 'me' ? 'proj:' : 'who:') !== 0
			)
				state.view = 'today';
		};
		// Shown a moment ago: draw the snapshot now and refresh in the background.
		if (restoreView()) {
			try {
				fixView();
				draw();
			} catch (evt) {
				state.ai = null;
			}
		}
		await refreshData();
		if (!state || state.root !== node) return;
		fixView();
		// A drawer or sheet opened from the instant draw is left alone; the next poll redraws after it closes.
		if (!(state.sheet || state.layer || state.sel)) draw();
		queuePoll();
	}
	function unmountPage() {
		if (!state) return;
		rememberView();
		clearTimeout(state.poll);
		clearTimeout(state.qT);
		document.removeEventListener('keydown', handleKey);
		window.removeEventListener('resize', handleResize);
		document.removeEventListener('scroll', fitSideColumn, { capture: true });
		state = null;
	}

	// Naota opens one Kanban job on screen (ui-actions.js, action open_task): switch to Naota's tab and show
	// that job.
	function showJob(ref) {
		return openById(`k:${String(ref || '').replace(/^k:/, '')}`);
	}
	// A `#task=<id>` link (runDeepLink in console.js) opens one item: a Kanban job (k:), a reminder (r:) or one
	// of the owner's tasks (m:). It switches to the item's tab, reloads once if the item was made a moment ago
	// and is not listed yet, and returns false when this brain has no such item.
	async function openById(id) {
		if (!state || !state.ai) return false;
		id = String(id || '');
		const tab = id.indexOf('m:') === 0 ? 'me' : 'ai';
		if (state.tab !== tab) switchTab(tab);
		if (!findItem(id)) {
			await refreshData();
			if (!state) return false;
		}
		if (!findItem(id)) return false;
		// A morning sheet raised by switchTab("me") would cover the item the link asked for, so close it.
		if (state.sheet && state.sheet.kind === 'morning') state.sheet = null;
		showDetail(id);
		return true;
	}

	window.NaotaTasks = {
		mount: mountPage,
		unmount: unmountPage,
		show: showJob,
		ready: () => !!(state && state.ai),
		openItem: openById,
		morning: (force) => morningPrompt(force),
		_model: pureApi,
	};
})();
