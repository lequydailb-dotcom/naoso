/* The Webhooks page.
 *
 * Each webhook is a private address. When another system calls it (a form on a landing page, a payment notice, a
 * sheet), Naota runs a workflow, a written job or one tool with that event, then tells the owner the way a reminder
 * would. The server side lives in server/webhook_triggers.py.
 *
 * The secret key can only be shown at the moment it is made or rotated: the server stores just a hash of it.
 *
 * A hook has three parts (spec §12): Configuration, Events, Health. Two switches are kept apart on purpose:
 * receiving (off = new calls are refused) and processing (paused = calls are still taken and stored, up to the
 * quotas, but nothing runs). The test send first lists what each action would do, then sends for real. An event opens
 * on its timeline with the body masked; seeing it raw asks first and the server writes that down. Processing an event
 * again also previews first and names the actions that already succeeded. Every save carries the revision it started
 * from, so a 409 means somebody else saved in between.
 *
 * Layout: a thin overview (one row of figures, plus a banner when a run waits for the owner), then one folded row per
 * hook with a strip of its latest runs. A row opens a single popup (centred on a computer, a bottom sheet on a phone)
 * that only the owner closes. Tabs, filters, an event's page, the test send and the advanced rules all change what is
 * inside it; the popup itself is never rebuilt. No page title is drawn here because the page header already reads
 * "Webhook" and the owner did not want the space spent twice.
 *
 * The *Html helpers are pure so node can test them; `mount` is where the page talks to the server.
 */
(function () {
	'use strict';

	// Looked up on every call, not once: the node tests can install a fake window after loading this file.
	function win() {
		return typeof window !== 'undefined' ? window : null;
	}

	// Translation with {name} slots filled here, so the tests (no window.t) see the same text as the page.
	function tw(key, vars) {
		var w = win();
		var text = w && w.t ? w.t(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, function (slot, name) {
			return Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : slot;
		});
	}

	var ENTITY = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ENTITY[ch];
		});
	}

	function ic(name) {
		var w = win();
		return w && w.ic ? w.ic(name) : '';
	}

	// The (i) button comes from info-tip.js. Without it (under node) the explanation is simply drawn in place.
	function infoKit() {
		var w = win();
		return (w && w.NaotaInfo) || null;
	}
	function infoBtn() {
		var kit = infoKit();
		return kit ? kit.btn(tw('info.more')) : '';
	}
	function infoBody(html) {
		var kit = infoKit();
		return kit ? kit.body(html) : '<div class="info-body">' + html + '</div>';
	}

	// ---- small markup pieces shared by the views ----

	function dimLine(html) {
		return '<div class="dim" style="color:var(--text3)">' + html + '</div>';
	}
	function warnLine(text) {
		return '<div style="color:var(--warn-ink)">' + esc(text) + '</div>';
	}
	function emptyNote(key) {
		return '<div class="wh-empty">' + esc(tw(key)) + '</div>';
	}
	function chip(extraClass, inner) {
		return '<span class="wh-chip' + extraClass + '">' + inner + '</span>';
	}
	function backButton(key) {
		return (
			'<button type="button" class="wh-back whBack">' +
			ic('chevron-left') +
			' ' +
			esc(tw(key)) +
			'</button>'
		);
	}
	function subTitle(key) {
		return '<h3 class="wh-subh">' + esc(tw(key)) + '</h3>';
	}
	function prettyJson(value) {
		return JSON.stringify(value, null, 2);
	}
	// Long text boxes scroll inside themselves instead of stretching the popup.
	var SCROLL_PRE = 'white-space:pre-wrap;word-break:break-word;max-height:320px;overflow:auto';

	// ---- vocabulary: statuses, states and the tone each one is drawn in ----

	// Same ceiling as TEXT_MAX in server/webhook_triggers.py: the box refuses more, so a save never trims the text.
	var WH_TEXT_MAX = 5000;
	var LEVEL_KEY = { suggest: 'wh.level_suggest', auto: 'wh.level_auto', full: 'wh.level_full' };
	var STATUS_KEY = {
		done: 'wh.st_done',
		failed: 'wh.st_failed',
		waiting: 'wh.st_waiting',
		silent: 'wh.st_silent',
		queued: 'wh.st_queued',
		running: 'wh.st_running',
		unknown: 'wh.st_unknown',
		dead: 'wh.st_dead',
		filtered: 'wh.st_filtered',
		invalid: 'wh.st_invalid',
		duplicate: 'wh.st_duplicate',
		received: 'wh.st_received',
		blocked: 'wh.st_blocked',
		cancelled: 'wh.st_cancelled',
	};
	// The spec's own words for where an event stands (§7); the internal status only adds detail in brackets.
	var STATE_KEY = {
		ignored: 'wh.ss_ignored',
		quarantined: 'wh.ss_quarantined',
		processing: 'wh.ss_processing',
		waiting: 'wh.ss_waiting',
		done: 'wh.ss_done',
		partial_failed: 'wh.ss_partial_failed',
		failed: 'wh.ss_failed',
		cancelled: 'wh.ss_cancelled',
	};
	// Statuses whose word already says the same as the state: no bracket needed for them.
	var ECHOES = { done: 'done', failed: 'failed', waiting: 'waiting', cancelled: 'cancelled' };

	function stateWord(run) {
		var status = run.status || 'done';
		var plain = tw(STATUS_KEY[status] || 'wh.st_done');
		var stateKey = run.state && STATE_KEY[run.state];
		if (!stateKey) return plain;
		var said = tw(stateKey);
		return ECHOES[status] === run.state ? said : said + ' (' + plain + ')';
	}

	// Events are kept on disk (server/webhook_store.py). A run that may have acted just before the server stopped is
	// "unknown": only the owner, after looking outside, can say whether it happened (Mark done) or not (Retry).
	var RETRYABLE = { failed: 1, unknown: 1, dead: 1, blocked: 1 };

	// Every status gets a colour and an icon so a run reads at a glance: green ran, grey skipped, blue in flight,
	// amber waits for the owner, red failed.
	var TONE = {
		done: 'ok',
		silent: 'ok',
		failed: 'bad',
		dead: 'bad',
		invalid: 'bad',
		waiting: 'ask',
		unknown: 'ask',
		blocked: 'ask',
		queued: 'run',
		running: 'run',
		received: 'run',
		filtered: 'calm',
		duplicate: 'calm',
		cancelled: 'calm',
	};
	var TONE_ICON = {
		ok: 'check',
		bad: 'x',
		ask: 'circle-help',
		run: 'loader-circle',
		calm: 'minus',
	};
	function tone(status) {
		return TONE[status || 'done'] || 'ok';
	}
	function statusIcon(look) {
		return '<span class="wh-st wh-t-' + look + '">' + ic(TONE_ICON[look]) + '</span>';
	}

	// "[SILENT]" from an agent only means "nothing to report", which the state word already says.
	function shownResult(run) {
		var text = String(run.result || run.error || '').trim();
		return /^\[SILENT\]$/i.test(text) ? '' : text;
	}
	function runId(run) {
		return run.run_id || run.id || '';
	}

	// ---- dates and times ----

	function two(n) {
		return String(n).padStart(2, '0');
	}
	function dayId(ts) {
		var when = new Date(ts * 1000);
		return when.getFullYear() + '-' + two(when.getMonth() + 1) + '-' + two(when.getDate());
	}
	function sameDay(a, b) {
		return (
			a.getFullYear() === b.getFullYear() &&
			a.getMonth() === b.getMonth() &&
			a.getDate() === b.getDate()
		);
	}
	// {word: "Today", date: "01/11"}, {word: "Yesterday", date: "31/10"}, or the date alone as the word.
	function dayTitle(ts, now) {
		var when = new Date(ts * 1000);
		var today = new Date((now || Date.now() / 1000) * 1000);
		var yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
		var shortDate = two(when.getDate()) + '/' + two(when.getMonth() + 1);
		var named = '';
		if (sameDay(when, today)) named = tw('wh.today');
		else if (sameDay(when, yesterday)) named = tw('wh.yesterday');
		return named ? { word: named, date: shortDate } : { word: shortDate, date: '' };
	}
	function clock(ts) {
		if (!ts) return '';
		var when = new Date(ts * 1000);
		return two(when.getHours()) + ':' + two(when.getMinutes());
	}
	function stamp(ts) {
		if (!ts) return '';
		var when = new Date(ts * 1000);
		return clock(ts) + ' ' + two(when.getDate()) + '/' + two(when.getMonth() + 1);
	}
	// A date box as epoch seconds at local midnight; the "until" box counts its whole day.
	function dateBoxSeconds(input, endOfDay) {
		if (!input || !input.value) return 0;
		var midnight = new Date(input.value + 'T00:00:00');
		if (isNaN(midnight.getTime())) return 0;
		return midnight.getTime() / 1000 + (endOfDay ? 86400 : 0);
	}

	// ---- the list of runs and one run's page ----

	// One run: icon, time, state in words, short result. With an id the whole row is a button that opens the run's
	// page inside the popup (whEvInfo); what can be done with the run lives on that page.
	function eventRowHtml(run) {
		var status = run.status || 'done';
		var look = tone(status);
		var id = runId(run);
		var result = shownResult(run);
		var body =
			statusIcon(look) +
			'<span class="wh-tm">' +
			esc(clock(run.at || run.received_at)) +
			'</span>' +
			'<span class="wh-eb"><span class="wh-w wh-w-' +
			look +
			'">' +
			esc(stateWord(run)) +
			'</span>' +
			(result ? '<span class="wh-r">' + esc(result.slice(0, 240)) + '</span>' : '') +
			'</span>' +
			(id ? '<span class="wh-chev">' + ic('chevron-right') + '</span>' : '');
		var cls = 'wh-ev wh-ev-' + esc(status);
		if (!id) return '<div class="' + cls + '">' + body + '</div>';
		return (
			'<button type="button" class="' +
			cls +
			' whEvInfo" data-ev="' +
			esc(id) +
			'" data-st="' +
			esc(status) +
			'">' +
			body +
			'</button>'
		);
	}

	// Runs under a line per day. `prev` is the day of the last row already on screen, so a further page continues
	// under it instead of repeating the heading.
	function rowsHtml(list, prev, now) {
		var day = prev || '';
		return (list || [])
			.map(function (run) {
				var ts = run.at || run.received_at;
				var heading = '';
				if (ts && dayId(ts) !== day) {
					day = dayId(ts);
					var title = dayTitle(ts, now);
					heading =
						'<div class="wh-day" data-day="' +
						day +
						'">' +
						esc(title.word) +
						(title.date ? ' <span>' + esc(title.date) + '</span>' : '') +
						'</div>';
				}
				return heading + eventRowHtml(run);
			})
			.join('');
	}

	function runButton(cls, id, label) {
		return '<button class="wh-btn ' + cls + '" data-ev="' + id + '">' + label + '</button>';
	}
	// The buttons a run offers, depending on its status.
	function eventActionsHtml(run) {
		var status = run.status || 'done';
		var id = esc(runId(run));
		var buttons = [];
		if (RETRYABLE[status]) buttons.push(runButton('whEvRetry', id, esc(tw('wh.retry'))));
		if (status === 'unknown' || status === 'waiting') {
			buttons.push(runButton('whEvDone', id, ic('check') + ' ' + esc(tw('wh.mark_done'))));
		}
		// A failed body stays stored until the owner settles or deletes it (spec §11). Settling, without sending again
		// (handled by hand, or given up), hands the body back to the normal retention.
		if (status === 'failed' || status === 'dead') {
			buttons.push(runButton('ghost whEvSettle', id, esc(tw('wh.ev_settle'))));
			buttons.push(runButton('ghost danger whEvDel', id, esc(tw('wh.ev_delete'))));
		}
		return buttons.length ? '<div class="wh-acts">' + buttons.join('') + '</div>' : '';
	}

	// A run's own page: the way back, what happened, what the owner can do, then the server's detail when it arrives.
	function eventViewHtml(run, event) {
		var status = run.status || (event && event.status) || 'done';
		var look = tone(status);
		var ts = run.at || run.received_at || (event && event.received_at);
		var day = ts ? dayTitle(ts) : null;
		var result = shownResult(run);
		var when = day
			? '<span>' +
				esc(clock(ts)) +
				' · ' +
				esc(day.word) +
				(day.date ? ' ' + esc(day.date) : '') +
				'</span>'
			: '';
		var detail = event
			? detailHtml(event)
			: '<div class="wh-dim">' + ic('loader-circle') + '</div>';
		return (
			backButton('wh.back_events') +
			'<div class="wh-evhead">' +
			statusIcon(look) +
			'<div><b class="wh-w wh-w-' +
			look +
			'">' +
			esc(stateWord(run)) +
			'</b>' +
			when +
			'</div></div>' +
			(result ? '<div class="wh-evres">' + esc(result) + '</div>' : '') +
			eventActionsHtml(Object.assign({}, run, { status: status })) +
			'<div class="whEvDetail">' +
			detail +
			'</div>'
		);
	}

	// ---- an event in detail: how each action went, why the rules decided, the timeline, the body ----

	var BRANCH_KEY = {
		completed: 'wh.br_completed',
		accepted: 'wh.br_accepted',
		failed: 'wh.br_failed',
		unknown: 'wh.br_unknown',
		pending: 'wh.br_pending',
		retry: 'wh.br_retry',
		running: 'wh.br_running',
		silent: 'wh.br_silent',
		waiting: 'wh.br_waiting',
		cancelled: 'wh.br_cancelled',
		approval: 'wh.br_approval',
	};

	// One action of the event: its state, what the receiver answered, its delivery id, and Approve / Reject when it
	// is held for the owner.
	function branchHtml(event, branch) {
		var bad = branch.status === 'failed' || branch.status === 'unknown';
		var decide = '';
		if (branch.status === 'approval') {
			var data =
				' data-ev="' + esc(event.id) + '" data-act="' + esc(branch.action_id) + '" data-d="';
			decide =
				'<div class="wf-actions"><button class="s-btn whApprove"' +
				data +
				'approve">' +
				esc(tw('wh.approve')) +
				'</button><button class="s-btn-ghost whApprove"' +
				data +
				'reject">' +
				esc(tw('wh.reject')) +
				'</button></div>';
		}
		return (
			'<div class="wh-br wh-br-' +
			esc(branch.status) +
			'" style="color:' +
			(bad ? 'var(--warn-ink)' : 'var(--text2)') +
			'"><b>' +
			esc(branch.action_id) +
			'</b> (' +
			esc(branch.kind) +
			') · ' +
			esc(tw(BRANCH_KEY[branch.status] || 'wh.br_pending')) +
			(branch.detail ? ' · ' + esc(branch.detail) : '') +
			(branch.receipt && branch.receipt.ref ? ' · ' + esc(branch.receipt.ref) : '') +
			dimLine(esc(tw('wh.delivery')) + ' <code>' + esc(branch.delivery_id) + '</code>') +
			decide +
			'</div>'
		);
	}

	var STOPPED_BY_RULES = ['filtered', 'invalid', 'duplicate'];

	function detailHtml(event) {
		if (!event) return '';
		var branches = (event.branches || [])
			.map(function (branch) {
				return branchHtml(event, branch);
			})
			.join('');
		var trace = event.trace || {};
		var stopped = STOPPED_BY_RULES.indexOf(event.status) !== -1;
		var why = '';
		if (trace.filter || trace.schema || trace.mapping || trace.duplicate_of) {
			why = simHtml({
				ok: true,
				decision: stopped ? event.status : 'ran',
				reason: stopped ? event.error || '' : '',
				trace: trace,
				fields: event.fields || {},
			});
		}
		var parts = branches + why;
		if (!parts && !(event.timeline || []).length) return dimLine(esc(tw('wh.no_detail')));
		var replay = event.id
			? '<div class="wf-actions" style="margin-top:6px"><button class="s-btn-ghost whReplay" data-ev="' +
				esc(event.id) +
				'">' +
				esc(tw('wh.replay')) +
				'</button></div><div class="whReplayOut"></div>'
			: '';
		return timelineHtml(event.timeline) + parts + payloadHtml(event) + replay;
	}

	// Spec §12 steps: received, verified, parsed, filter, duplicate, dispatch, attempt, receipt, result, notice.
	var STEP_KEY = {
		received: 'wh.tl_received',
		verified: 'wh.tl_verified',
		parsed: 'wh.tl_parsed',
		filter: 'wh.tl_filter',
		duplicate: 'wh.tl_duplicate',
		duplicate_delivery: 'wh.tl_duplicate_delivery',
		ignored: 'wh.tl_ignored',
		quarantined: 'wh.tl_quarantined',
		dispatch: 'wh.tl_dispatch',
		attempt: 'wh.tl_attempt',
		receipt: 'wh.tl_receipt',
		result: 'wh.tl_result',
		notice: 'wh.tl_notice',
	};
	// A step turns amber when the server's own words say it went wrong; the page does not guess beyond that.
	function stepHtml(step) {
		var troubled =
			/fail|error|unknown|timeout/i.test(String(step.detail || '')) || step.step === 'quarantined';
		return (
			'<li class="wh-tl-step' +
			(troubled ? ' ask' : '') +
			'"><span class="wh-tl-t">' +
			esc(stamp(step.at)) +
			'</span> <b>' +
			esc(tw(STEP_KEY[step.step] || step.step)) +
			'</b>' +
			(step.detail ? ' · ' + esc(step.detail) : '') +
			'</li>'
		);
	}
	function timelineHtml(steps) {
		if (!steps || !steps.length) return '';
		return (
			'<div class="wh-tl"><div class="wh-subh">' +
			esc(tw('wh.timeline')) +
			'</div><ol class="wh-tl-list">' +
			steps.map(stepHtml).join('') +
			'</ol></div>'
		);
	}

	// The body as the server returned it: masked, unless the owner asked to see it raw (which the server records).
	function payloadHtml(event) {
		if (event.payload == null || event.payload === '') return '';
		var title = tw(event.masked === false ? 'wh.payload_raw' : 'wh.payload_masked');
		var reveal =
			event.masked !== false && event.id
				? '<button class="s-btn-ghost whRaw" data-ev="' +
					esc(event.id) +
					'">' +
					esc(tw('wh.view_raw')) +
					'</button>'
				: '';
		return (
			'<details class="wh-payload" style="margin-top:4px"><summary style="cursor:pointer">' +
			esc(title) +
			'</summary><pre class="whPayload" style="' +
			SCROLL_PRE +
			';font-size:16px">' +
			esc(event.payload) +
			'</pre>' +
			reveal +
			'</details>'
		);
	}

	// What the hook, as configured now, would do with an old event. Actions that already succeeded would act again.
	function replayHtml(preview) {
		if (!preview || !preview.ok) return warnLine((preview && preview.error) || tw('wh.save_err'));
		if (preview.decision !== 'run') {
			return warnLine(tw('wh.replay_no_run', { why: preview.reason || preview.decision }));
		}
		// The order's business key belongs to another event: it ran there, so it is not offered here a second time.
		if (preview.duplicate_of) return warnLine(tw('wh.replay_dup', { id: preview.duplicate_of }));
		var repeats = (preview.may_repeat || []).length
			? '<div class="wh-need" style="color:var(--warn-ink)">' +
				esc(tw('wh.replay_repeat', { names: preview.may_repeat.join(', ') })) +
				'</div>'
			: '';
		return (
			planHtml(preview.deliveries) +
			repeats +
			'<div class="wf-actions"><button class="s-btn whReplayGo" data-ev="' +
			esc(preview.id || '') +
			'">' +
			esc(tw('wh.replay_go')) +
			'</button></div>'
		);
	}

	function dependencyName(dep) {
		return typeof dep === 'string' ? dep : dep.action || dep.id;
	}
	// One action of a plan: does it run, against what, does it wait for approval or for another action, why not.
	function planRowHtml(step) {
		var notes = '';
		if (step.target) notes += ' → <code>' + esc(step.target) + '</code>';
		if (step.needs_approval) notes += ' · ' + esc(tw('wh.plan_approval'));
		if ((step.depends_on || []).length) {
			notes +=
				' · ' + esc(tw('wh.plan_after', { names: step.depends_on.map(dependencyName).join(', ') }));
		}
		if (step.already_succeeded) notes += ' · ' + esc(tw('wh.plan_done_before'));
		if (!step.runs && step.why_not) notes += ' · ' + esc(step.why_not);
		if (step.args) {
			notes +=
				'<div><code style="word-break:break-all">' +
				esc(JSON.stringify(step.args)) +
				'</code></div>';
		}
		return (
			'<div class="wh-plan-row" style="color:' +
			(step.runs ? 'var(--text2)' : 'var(--text3)') +
			'">' +
			ic(step.runs ? 'check' : 'x') +
			' <b>' +
			esc(step.action) +
			'</b> (' +
			esc(step.kind) +
			')' +
			notes +
			'</div>'
		);
	}
	function planHtml(list) {
		if (!list || !list.length) return dimLine(esc(tw('wh.plan_none')));
		return '<div class="wh-plan">' + list.map(planRowHtml).join('') + '</div>';
	}

	// ---- health (spec §12) ----

	function megabytes(bytes) {
		return ((bytes || 0) / 1048576).toFixed(1) + ' MB';
	}
	function duration(seconds) {
		if (seconds == null) return '-';
		return seconds < 120 ? Math.round(seconds) + ' s' : Math.round(seconds / 60) + ' min';
	}
	// A figure that needs the owner's eye is drawn amber.
	function healthTile(key, value, alarm) {
		return (
			'<div class="wh-h' +
			(alarm ? ' ask' : '') +
			'"><span>' +
			esc(tw(key)) +
			'</span><b>' +
			esc(value) +
			'</b></div>'
		);
	}
	function healthGroup(key, tiles) {
		return (
			'<div class="wh-hsec">' +
			esc(tw(key)) +
			'</div><div class="wh-hgrid">' +
			tiles.join('') +
			'</div>'
		);
	}
	// Four groups of tiles rather than one long list. "Received" (a 202) is kept apart from "processed": accepting a
	// call is not the same as finishing the order behind it.
	function healthHtml(stats) {
		if (!stats) return '';
		var errors = (stats.errors_by_target || [])
			.map(function (e) {
				return e.action_id + ' (' + e.kind + ') ' + e.n;
			})
			.join(', ');
		var ack = stats.ack_p50_ms == null ? '-' : stats.ack_p50_ms + ' / ' + stats.ack_p95_ms + ' ms';
		var disk =
			megabytes(stats.db_bytes) +
			' + WAL ' +
			megabytes(stats.wal_bytes) +
			' / ' +
			megabytes(stats.cap);
		var flow = [
			healthTile('wh.h_received', stats.received || 0),
			healthTile('wh.h_matched', stats.matched || 0),
			healthTile('wh.h_ignored', stats.ignored || 0),
			healthTile('wh.h_quarantined', stats.quarantined || 0, stats.quarantined),
			healthTile(
				'wh.h_duplicates',
				(stats.duplicate_deliveries || 0) + ' / ' + (stats.duplicate_business || 0),
			),
		];
		var waiting = [
			healthTile('wh.h_backlog', stats.backlog || 0),
			healthTile('wh.h_oldest', duration(stats.oldest_open_age_s), stats.oldest_open_age_s > 3600),
			healthTile('wh.h_retry', stats.retry_wait || 0),
			healthTile('wh.h_dead', stats.dead || 0, stats.dead),
			healthTile('wh.h_unknown', stats.unknown || 0, stats.unknown),
			healthTile('wh.h_blocked', stats.blocked || 0, stats.blocked),
		];
		var speed = [
			healthTile('wh.h_ack', ack),
			healthTile(
				'wh.h_processing',
				duration(stats.processing_p50_s) + ' / ' + duration(stats.processing_p95_s),
			),
			healthTile('wh.h_ai', stats.ai_calls || 0),
			errors ? healthTile('wh.h_errors', errors, true) : '',
		];
		var store = [
			healthTile('wh.h_sql_busy', stats.sql_busy || 0, stats.sql_busy),
			healthTile('wh.h_db', disk, stats.level && stats.level !== 'ok'),
		];
		return (
			'<div class="wh-health"><div class="wh-hint">' +
			esc(tw('wh.h_note')) +
			'</div>' +
			healthGroup('wh.hg_flow', flow) +
			healthGroup('wh.hg_wait', waiting) +
			healthGroup('wh.hg_speed', speed) +
			healthGroup('wh.hg_store', store) +
			'</div>'
		);
	}

	// ---- rules: a dry run of the rules on a sample body (POST /webhooks/simulate); nothing is stored or run ----

	var SIM_KEY = {
		run: 'wh.sim_run',
		ran: 'wh.sim_ran',
		filtered: 'wh.sim_filtered',
		invalid: 'wh.sim_invalid',
		duplicate: 'wh.sim_duplicate',
	};
	function checkLine(passed, text) {
		return (
			'<div class="wh-sim-step ' +
			(passed ? 'pass' : 'fail') +
			'" style="color:' +
			(passed ? 'var(--text2)' : 'var(--warn-ink)') +
			'">' +
			ic(passed ? 'check' : 'x') +
			' ' +
			esc(text) +
			'</div>'
		);
	}
	function shown(value) {
		if (value === null || value === undefined) return '∅';
		return typeof value === 'object' ? JSON.stringify(value) : String(value);
	}
	function simHtml(sim) {
		if (!sim || !sim.ok) return warnLine((sim && sim.error) || tw('wh.save_err'));
		var trace = sim.trace || {};
		var html =
			'<div class="wh-sim-head"><b>' +
			esc(tw(SIM_KEY[sim.decision] || 'wh.sim_run')) +
			'</b>' +
			(sim.reason ? ' · ' + esc(sim.reason) : '') +
			'</div>';
		(trace.schema || []).forEach(function (rule) {
			html += checkLine(rule.pass, tw('wh.sim_schema') + ' ' + rule.path + ': ' + rule.why);
		});
		(trace.filter || []).forEach(function (rule) {
			// A stored trace keeps no values (spec §7); only a dry run has the value it compared.
			var seen =
				('value' in rule ? ' ' + shown(rule.value) : '') +
				('actual' in rule ? ' (' + shown(rule.actual) + ')' : '');
			html += checkLine(rule.pass, tw('wh.sim_filter') + ' ' + rule.path + ' ' + rule.op + seen);
		});
		var fields = sim.fields || {};
		var names = Object.keys(fields);
		if (names.length) {
			html +=
				'<div class="wh-sim-fields" style="margin-top:4px"><b>' +
				esc(tw('wh.sim_fields')) +
				'</b>' +
				names
					.map(function (name) {
						return '<div><code>' + esc(name) + '</code>: ' + esc(shown(fields[name])) + '</div>';
					})
					.join('') +
				'</div>';
		}
		if (sim.business_key) {
			html +=
				'<div>' +
				esc(tw('wh.sim_key')) +
				' <code>' +
				esc(sim.business_key.scope + '/' + sim.business_key.key) +
				'</code></div>';
		}
		if (sim.prompt) {
			html +=
				'<details style="margin-top:4px"><summary style="cursor:pointer">' +
				esc(tw('wh.sim_prompt')) +
				'</summary><pre style="' +
				SCROLL_PRE +
				'">' +
				esc(sim.prompt) +
				'</pre></details>';
		}
		return html;
	}

	// ---- delivery settings: how the owner hears about runs, limits, AI budget, how long events are kept ----

	var NOTIFY = ['all', 'errors_only', 'daily_digest', 'none'];
	var NOTIFY_KEY = {
		all: 'wh.notify_all',
		errors_only: 'wh.notify_errors_only',
		daily_digest: 'wh.notify_daily_digest',
		none: 'wh.notify_none',
	};
	// [field, box class, label, min, max]. The first table lives under hook.limits, the second on the hook itself.
	var LIMIT_FIELDS = [
		['per_minute', 'whPerMin', 'wh.lim_minute', 1, 6000],
		['per_hour', 'whPerHour', 'wh.lim_hour', 0, 100000],
		['per_day', 'whPerDay', 'wh.lim_day', 0, 1000000],
		['backlog', 'whBacklog', 'wh.lim_backlog', 1, 100000],
	];
	var HOOK_FIELDS = [
		['ai_per_hour', 'whAiHour', 'wh.ai_hour', 0, 1000],
		['ai_per_day', 'whAiDay', 'wh.ai_day', 0, 5000],
		['retention_days', 'whKeep', 'wh.keep_days', 1, 365],
	];
	function numberBox(field, value) {
		return (
			'<label style="display:inline-block;margin:4px 12px 0 0">' +
			esc(tw(field[2])) +
			' <input class="' +
			field[1] +
			'" type="number" inputmode="numeric" min="' +
			field[3] +
			'" max="' +
			field[4] +
			'" value="' +
			esc(value == null ? '' : value) +
			'" style="width:96px;font-size:16px"></label>'
		);
	}
	function settingsHtml(hook) {
		var limits = hook.limits || {};
		var picked = hook.notify || 'all';
		var options = NOTIFY.map(function (mode) {
			return (
				'<option value="' +
				mode +
				'"' +
				(picked === mode ? ' selected' : '') +
				'>' +
				esc(tw(NOTIFY_KEY[mode])) +
				'</option>'
			);
		}).join('');
		var boxes = LIMIT_FIELDS.map(function (field) {
			return numberBox(field, limits[field[0]]);
		})
			.concat(
				HOOK_FIELDS.map(function (field) {
					return numberBox(field, hook[field[0]]);
				}),
			)
			.join('');
		return (
			'<div class="wh-settings" style="margin-top:6px"><label style="display:block">' +
			esc(tw('wh.notify_label')) +
			' <select class="whNotify loop-sel" style="font-size:16px">' +
			options +
			'</select></label>' +
			boxes +
			'<label style="display:block;margin-top:6px"><input type="checkbox" class="whAiTriage"' +
			(hook.ai_triage ? ' checked' : '') +
			'> ' +
			esc(tw('wh.ai_triage')) +
			'</label></div>'
		);
	}
	function readSettings(host) {
		function number(cls) {
			var raw = host.querySelector('.' + cls).value;
			return raw === '' ? null : parseInt(raw, 10);
		}
		var limits = {};
		LIMIT_FIELDS.forEach(function (field) {
			var value = number(field[1]);
			if (value !== null && !isNaN(value)) limits[field[0]] = value;
		});
		var triage = host.querySelector('.whAiTriage');
		return {
			notify: host.querySelector('.whNotify').value,
			limits: limits,
			ai_per_hour: number('whAiHour'),
			ai_per_day: number('whAiDay'),
			retention_days: number('whKeep'),
			ai_triage: triage ? triage.checked : undefined,
		};
	}

	function codeBox(cls, minHeight, text) {
		return (
			'<textarea class="' +
			cls +
			'" spellcheck="false" style="width:100%;min-height:' +
			minHeight +
			'px;font-family:monospace">' +
			esc(text) +
			'</textarea>'
		);
	}
	function blockLabel(key) {
		return '<label style="display:block;margin-top:6px">' + esc(tw(key)) + '</label>';
	}
	function rulesPanelHtml(hook) {
		var rules = hook.rules && Object.keys(hook.rules).length ? prettyJson(hook.rules) : '';
		var actions = hook.actions && hook.actions.length ? prettyJson(hook.actions) : '';
		var signed = hook.verify && hook.verify.provider && hook.verify.provider !== 'none';
		var verifyHint =
			esc(tw('wh.verify_hint')) +
			(hook.adapter_status === 'unverified' ? ' ' + esc(tw('wh.adapter_unverified')) : '');
		return (
			'<div class="wh-rules" style="margin-top:8px;padding:10px;border:1px solid var(--hairline);border-radius:8px">' +
			settingsHtml(hook) +
			dimLine(esc(tw('wh.rules_hint'))) +
			blockLabel('wh.rules_label') +
			codeBox('whRulesTxt', 140, rules) +
			blockLabel('wh.sample_label') +
			codeBox('whSample', 90, '') +
			'<div class="wf-actions" style="margin-top:6px"><button class="s-btn-ghost whSim">' +
			esc(tw('wh.simulate')) +
			'</button><button class="s-btn whRulesSave">' +
			esc(tw('wh.rules_save')) +
			'</button></div>' +
			blockLabel('wh.actions_label') +
			dimLine(esc(tw('wh.actions_hint'))) +
			codeBox('whActsTxt', 110, actions) +
			blockLabel('wh.verify_label') +
			dimLine(verifyHint) +
			codeBox('whVerifyTxt', 60, signed ? prettyJson(hook.verify) : '') +
			'<div class="whSimOut" style="margin-top:6px"></div></div>'
		);
	}

	// A JSON text box: {empty} when blank, {bad} when it does not parse, else {value}.
	function parseBox(text) {
		var trimmed = String(text || '').trim();
		if (!trimmed) return { empty: true };
		try {
			return { value: JSON.parse(trimmed) };
		} catch (e) {
			return { bad: true };
		}
	}
	// The rules box: blank means no rules; text that is not JSON is reported to the owner, never sent.
	function readRules(text) {
		var box = parseBox(text);
		if (box.empty) return { ok: true, rules: {} };
		return box.bad ? { ok: false } : { ok: true, rules: box.value };
	}
	// The actions box: blank means none, so the hook's own task or workflow runs. Masked header values ("••••") go
	// back untouched and the server keeps the stored secret for them.
	function readActions(text) {
		var box = parseBox(text);
		if (box.empty) return { ok: true, actions: [] };
		return !box.bad && Array.isArray(box.value) ? { ok: true, actions: box.value } : { ok: false };
	}
	// The tool arguments box: blank means none; anything but a JSON object is null, and is not sent.
	function readArgs(text) {
		var box = parseBox(text);
		if (box.empty) return {};
		var value = box.value;
		return !box.bad && value && typeof value === 'object' && !Array.isArray(value) ? value : null;
	}

	// What the Test button reports. With rules, the sample is often stopped by them, and that is said plainly.
	function testText(reply) {
		if (!reply) return tw('wh.save_err');
		if (reply.accepted && reply.state === 'received') return tw('wh.test_received');
		if (reply.ok) {
			if (reply.ignored) return tw(STATUS_KEY[reply.ignored] || 'wh.st_filtered');
			if (reply.duplicate && reply.reason === 'business_key') return tw('wh.st_duplicate');
			return tw('wh.test_sent');
		}
		if (reply.error === 'invalid') {
			return tw('wh.st_invalid') + (reply.reason ? ': ' + reply.reason : '');
		}
		return reply.error || tw('wh.save_err');
	}

	// The event actions' error codes, in words. A 409 with its own message keeps the server's wording.
	var ERR_KEY = {
		not_found: 'wh.err_not_found',
		not_retryable: 'wh.err_not_retryable',
		not_unknown: 'wh.err_not_unknown',
		key_taken: 'wh.err_key_taken',
		not_waiting: 'wh.err_not_waiting',
		body_pruned: 'wh.err_body_pruned',
	};
	function errText(reply) {
		var code = reply && reply.error;
		if (reply && reply._status === 409 && code && !ERR_KEY[code]) return String(code);
		return tw(ERR_KEY[code] || 'wh.save_err');
	}

	// ---- the list row, the overview and the popup ----

	function brainName(brains, path) {
		var match = (brains || []).filter(function (b) {
			return b.path === path;
		})[0];
		if (match) return match.label || match.name;
		return (
			String(path || '')
				.split(/[\\/]/)
				.pop() || path
		);
	}

	function targetLine(hook) {
		if (hook.target === 'tool') return tw('wh.target_tool_line', { name: hook.tool || '' });
		// A hook made only of outside actions has no task or workflow of its own, so its actions are named instead.
		var outside = (hook.actions || []).filter(function (a) {
			return a.kind !== 'ai';
		});
		if (outside.length && hook.target !== 'workflow' && !String(hook.text || '').trim()) {
			var names = outside
				.map(function (a) {
					return a.id + ' (' + a.kind + ')';
				})
				.join(', ');
			return tw('wh.target_actions_line', { names: names });
		}
		if (hook.target === 'workflow') return tw('wh.target_wf_line', { name: hook.workflow });
		return tw('wh.target_task_line', { text: String(hook.text || '').slice(0, 80) });
	}

	// Something on this hook waits for the owner: an unknown or blocked event, counted by the server over the whole log
	// or visible in the recent history.
	function needsYou(hook) {
		if ((hook.unknown || 0) > 0 || (hook.blocked || 0) > 0) return true;
		return (hook.history || []).some(function (run) {
			return run.status === 'unknown' || run.status === 'blocked';
		});
	}
	function lamp(hook) {
		if (!hook.enabled) return 'off';
		return hook.paused ? 'paused' : 'on';
	}
	function stateChip(hook) {
		if (needsYou(hook))
			return chip(' wh-t-ask', ic('triangle-alert') + ' ' + esc(tw('wh.chip_need')));
		if (hook.failed) return chip(' wh-t-bad', esc(tw('wh.chip_failed', { n: hook.failed })));
		if (!hook.enabled) return chip('', esc(tw('wh.chip_off')));
		if (hook.paused) return chip(' wh-t-ask', esc(tw('wh.chip_paused')));
		return chip(' wh-t-ok', esc(tw('wh.chip_on')));
	}

	// The latest runs as thin bars, oldest first: one look tells whether the hook is healthy.
	function stripHtml(hook) {
		var runs = (hook.history || []).slice(0, 20).reverse();
		if (!runs.length) return '';
		var failed = 0;
		var asking = 0;
		var bars = runs
			.map(function (run) {
				var look = tone(run.status);
				if (look === 'bad') failed += 1;
				else if (look === 'ask') asking += 1;
				return (
					'<i class="wh-t-' +
					look +
					'" title="' +
					esc(clock(run.at) + ' ' + stateWord(run)) +
					'"></i>'
				);
			})
			.join('');
		var verdict = failed
			? tw('wh.strip_bad', { n: failed })
			: asking
				? tw('wh.strip_need', { n: asking })
				: tw('wh.strip_ok');
		var legend = tw('wh.strip', { n: runs.length, what: verdict });
		return (
			'<span class="wh-strip"><span class="wh-bars" role="img" aria-label="' +
			esc(legend) +
			'">' +
			bars +
			'</span><span class="wh-lg">' +
			esc(legend) +
			'</span></span>'
		);
	}

	// One hook, folded. Pressing it opens the popup (whOpen).
	function cardHtml(hook) {
		var count = hook.count || 0;
		var last = hook.last_at
			? tw('wh.last_short', { time: stamp(hook.last_at) })
			: tw('wh.never_run');
		return (
			'<button type="button" class="wh-row whOpen" data-hook="' +
			esc(hook.id) +
			'" aria-haspopup="dialog"><span class="wh-dot ' +
			lamp(hook) +
			'"></span><span class="wh-name">' +
			esc(hook.name) +
			' ' +
			stateChip(hook) +
			'</span><span class="wh-right"><span class="wh-num"><b>' +
			esc(count) +
			'</b><span>' +
			esc(tw('wh.runs_word')) +
			'</span></span><span class="wh-chev">' +
			ic('chevron-right') +
			'</span></span><span class="wh-meta"><span>' +
			ic('zap') +
			' ' +
			esc(targetLine(hook)) +
			'</span><span>' +
			ic('clock') +
			' ' +
			esc(last) +
			'</span><span class="wh-cnt">' +
			esc(tw('wh.count', { n: count })) +
			'</span></span>' +
			stripHtml(hook) +
			'</button>'
		);
	}

	function statTile(extraClass, value, key) {
		return (
			'<div class="wh-stat' +
			(extraClass ? ' ' + extraClass : '') +
			'"><b>' +
			esc(value) +
			'</b><span>' +
			esc(tw(key)) +
			'</span></div>'
		);
	}
	// The overview, one compact row (the owner asked to save space). `health` covers every hook over 24 h, when the
	// server answered.
	function statsHtml(hooks, health) {
		var live = hooks.filter(function (h) {
			return h.enabled && !h.paused;
		}).length;
		var waiting = hooks.reduce(function (total, h) {
			return total + (h.unknown || 0) + (h.blocked || 0);
		}, 0);
		var errors = null;
		if (health) {
			errors =
				(health.dead || 0) +
				(health.errors_by_target || []).reduce(function (total, e) {
					return total + (e.n || 0);
				}, 0);
		}
		return (
			statTile('', live + '/' + hooks.length, 'wh.s_on') +
			statTile('', health ? health.received || 0 : '-', 'wh.s_24h') +
			statTile(waiting ? 'ask' : '', waiting, 'wh.s_need') +
			statTile(errors ? 'bad' : '', errors == null ? '-' : errors, 'wh.s_err')
		);
	}

	// A banner while a run waits for the owner. It names the hooks, and "See" opens the first one on its events.
	function alertHtml(hooks) {
		var waiting = hooks.filter(needsYou);
		if (!waiting.length) return '';
		var count = waiting.reduce(function (total, h) {
			return total + Math.max(1, (h.unknown || 0) + (h.blocked || 0));
		}, 0);
		var names = waiting
			.map(function (h) {
				return h.name;
			})
			.join(', ');
		return (
			'<div class="wh-alert">' +
			ic('triangle-alert') +
			'<div class="wh-alert-t"><b>' +
			esc(tw('wh.alert_need', { n: count })) +
			'</b><span>' +
			esc(names) +
			'</span></div><button type="button" class="wh-btn sm warn whOpen" data-hook="' +
			esc(waiting[0].id) +
			'" data-tab="ev">' +
			esc(tw('wh.see')) +
			'</button></div>'
		);
	}

	var VIEWS = [
		['all', 'wh.v_all'],
		['need', 'wh.v_need'],
		['paused', 'wh.v_paused'],
	];
	function inView(hook, view) {
		if (view === 'need') return needsYou(hook) || (hook.failed || 0) > 0;
		if (view === 'paused') return !hook.enabled || !!hook.paused;
		return true;
	}
	function viewsHtml(hooks, view) {
		return VIEWS.map(function (entry) {
			var count = hooks.filter(function (h) {
				return inView(h, entry[0]);
			}).length;
			return (
				'<button type="button" class="wh-segb whView' +
				(view === entry[0] ? ' on' : '') +
				'" data-v="' +
				entry[0] +
				'">' +
				esc(tw(entry[1])) +
				' <span class="wh-n' +
				(entry[0] === 'need' && count ? ' ask' : '') +
				'">' +
				count +
				'</span></button>'
			);
		}).join('');
	}
	function listHtml(hooks, view) {
		if (!hooks.length) return emptyNote('wh.empty');
		var visible = hooks.filter(function (h) {
			return inView(h, view);
		});
		if (!visible.length) return emptyNote('wh.v_empty');
		return visible
			.map(function (h) {
				return '<div class="wh-card' + (needsYou(h) ? ' need' : '') + '">' + cardHtml(h) + '</div>';
			})
			.join('');
	}

	var TABS = [
		['ev', 'wh.tab_events'],
		['cfg', 'wh.tab_cfg'],
		['health', 'wh.tab_health'],
	];
	// The popup's head: name, state, last run and the tabs. A refresh redraws only this, the body keeps its place.
	function headHtml(hook, tab) {
		var tripped = (hook.breakers || []).filter(function (b) {
			return b.open_until > Date.now() / 1000;
		});
		var lastRun = hook.last_at
			? tw('wh.last_run', {
					time: stamp(hook.last_at),
					status: tw(STATUS_KEY[hook.last_status] || 'wh.st_done'),
				})
			: tw('wh.never_run');
		var closeLabel = esc(tw('wh.close'));
		var breakerNote = tripped.length
			? '<div class="wh-need">' +
				esc(
					tw('wh.breaker_open', {
						names: tripped
							.map(function (b) {
								return b.action;
							})
							.join(', '),
					}),
				) +
				'</div>'
			: '';
		var tabs = TABS.map(function (entry) {
			return (
				'<button type="button" class="wh-segb whTab' +
				(entry[0] === tab ? ' sel' : '') +
				'" data-tab="' +
				entry[0] +
				'">' +
				esc(tw(entry[1])) +
				'</button>'
			);
		}).join('');
		return (
			'<span class="wh-grab"></span><div class="wh-dtop"><span class="wh-dot ' +
			lamp(hook) +
			'"></span><div class="wh-dtitle"><h2 id="whDlgTitle">' +
			ic('webhook') +
			' ' +
			esc(hook.name) +
			'</h2><div class="wh-meta">' +
			stateChip(hook) +
			'<span>' +
			ic('clock') +
			' ' +
			esc(lastRun) +
			'</span>' +
			(hook.count ? '<span>' + esc(tw('wh.count', { n: hook.count })) + '</span>' : '') +
			'</div></div><button type="button" class="wh-x whClose" aria-label="' +
			closeLabel +
			'" title="' +
			closeLabel +
			'">' +
			ic('x') +
			'</button></div>' +
			breakerNote +
			'<div class="wh-seg wh-tabs">' +
			tabs +
			'</div>'
		);
	}
	// A hook with something to settle, or with runs to follow, opens on Events; a fresh one on Configuration, where
	// its address is.
	function firstTab(hook) {
		if (needsYou(hook) || (hook.history || []).length || hook.count) return 'ev';
		return 'cfg';
	}

	var FILTERS = [
		['', 'wh.f_all'],
		['needs_you', 'wh.f_needs_you'],
		['failed,dead', 'wh.f_failed'],
		['ran', 'wh.f_ran'],
		['filtered,invalid,duplicate', 'wh.f_filtered'],
	];
	function eventsPaneHtml(hook) {
		var history = hook.history || [];
		var datesLabel = esc(tw('wh.f_dates'));
		var exportLabel = esc(tw('wh.export'));
		var chips = FILTERS.map(function (entry, index) {
			return (
				'<button type="button" class="wh-fchip whFilter' +
				(index ? '' : ' on') +
				'" data-f="' +
				entry[0] +
				'">' +
				esc(tw(entry[1])) +
				'</button>'
			);
		}).join('');
		var tools =
			'<div class="wh-tools"><label class="wh-search">' +
			ic('search') +
			'<input class="whQ" type="search" placeholder="' +
			esc(tw('wh.f_q')) +
			'"></label><button type="button" class="wh-ibtn whDates" aria-expanded="false" title="' +
			datesLabel +
			'" aria-label="' +
			datesLabel +
			'">' +
			ic('calendar') +
			'</button><a class="wh-ibtn" href="/webhooks/events/export?hook=' +
			encodeURIComponent(hook.id) +
			'&format=csv" download title="' +
			exportLabel +
			'" aria-label="' +
			exportLabel +
			'">' +
			ic('download') +
			'</a></div>';
		var dates =
			'<div class="wh-dates" hidden><label>' +
			esc(tw('wh.f_since')) +
			' <input class="whSince" type="date"></label><label>' +
			esc(tw('wh.f_until')) +
			' <input class="whUntil" type="date"></label></div>';
		var foot =
			'<div class="wh-foot"><button type="button" class="wh-btn ghost whMore">' +
			esc(tw('wh.more')) +
			'</button>' +
			(hook.failed
				? '<button type="button" class="wh-btn ghost whCloseFailed">' +
					esc(tw('wh.close_failed')) +
					'</button>'
				: '') +
			(hook.blocked
				? '<button type="button" class="wh-btn ghost whRetryBlocked">' +
					esc(tw('wh.retry_blocked')) +
					'</button>'
				: '') +
			'</div>';
		return (
			(needsYou(hook)
				? '<div class="wh-need">' +
					ic('triangle-alert') +
					' ' +
					esc(tw('wh.unknown_hint')) +
					'</div>'
				: '') +
			'<div class="wh-fchips">' +
			chips +
			'</div>' +
			tools +
			dates +
			'<div class="whLogRows">' +
			(history.length ? rowsHtml(history) : emptyNote('wh.no_events')) +
			'</div>' +
			foot
		);
	}

	function toggleRow(cls, on, title, state, label) {
		var said = esc(tw(label));
		return (
			'<div class="wh-swrow"><div class="wh-swt"><b>' +
			esc(tw(title)) +
			'</b><span>' +
			esc(tw(state)) +
			'</span></div><button type="button" class="wh-sw ' +
			cls +
			'" role="switch" aria-checked="' +
			(on ? 'true' : 'false') +
			'" aria-label="' +
			said +
			'" title="' +
			said +
			'"><span></span></button></div>'
		);
	}
	function iconButton(cls, icon, key) {
		return (
			'<button type="button" class="wh-btn ' +
			cls +
			'">' +
			ic(icon) +
			' ' +
			esc(tw(key)) +
			'</button>'
		);
	}
	// Where the caller puts the key: a signed provider, the legacy ?token= form, or the header.
	function keyHint(hook) {
		var verify = hook.verify;
		if (verify && verify.provider && verify.provider !== 'none') {
			return tw('wh.key_where_signed', { provider: verify.provider });
		}
		return tw(hook.query_token ? 'wh.key_where_legacy' : 'wh.key_where', {
			header: hook.token_header || 'X-Naota-Token',
		});
	}
	function configPaneHtml(hook, brains) {
		var hasRules = hook.rules && Object.keys(hook.rules).length;
		var chips =
			chip('', ic('zap') + ' ' + esc(targetLine(hook))) +
			chip('', ic('shield') + ' ' + esc(tw(LEVEL_KEY[hook.level] || 'wh.level_full'))) +
			chip('', ic('brain') + ' ' + esc(brainName(brains, hook.brain)));
		var address =
			'<div class="wh-field"><div class="wh-lbl">' +
			esc(tw('wh.lbl_url')) +
			'</div><div class="wh-url"><code>' +
			esc(hook.url) +
			'</code>' +
			iconButton('sm whCopy', 'copy', 'wh.copy_url') +
			'</div><div class="wh-hint">' +
			ic('key') +
			' ' +
			esc(keyHint(hook)) +
			'</div>' +
			(hook.ai_triage ? '<div class="wh-hint">' + esc(tw('wh.ai_triage_on')) + '</div>' : '') +
			'</div>';
		// Two switches, never one (spec §12): one for receiving, one for processing.
		var switches =
			toggleRow(
				'whToggle',
				hook.enabled,
				'wh.sw_recv',
				hook.enabled ? 'wh.receiving_on' : 'wh.receiving_off',
				hook.enabled ? 'wh.turn_off' : 'wh.turn_on',
			) +
			toggleRow(
				'whPause',
				!hook.paused,
				'wh.sw_proc',
				hook.paused ? 'wh.paused_on' : 'wh.paused_off',
				hook.paused ? 'wh.resume' : 'wh.pause',
			);
		var rulesButton =
			'<button type="button" class="wh-btn whRules' +
			(hasRules ? ' has-rules' : '') +
			'">' +
			ic('sliders-horizontal') +
			' ' +
			esc(tw('wh.rules')) +
			(hasRules ? ' ' + ic('check') : '') +
			'</button>';
		return (
			'<div class="wh-field"><div class="wh-lbl">' +
			esc(tw('wh.lbl_target')) +
			'</div><div class="wh-chips">' +
			chips +
			'</div></div>' +
			address +
			switches +
			'<div class="wh-acts wh-cfgacts">' +
			iconButton('whEdit', 'pencil', 'wh.edit') +
			iconButton('whTest', 'play', 'wh.test') +
			rulesButton +
			iconButton('ghost whRotate', 'key-round', 'wh.rotate') +
			'<span class="wh-sp"></span>' +
			iconButton('ghost danger whDel', 'trash-2', 'common.delete') +
			'</div>'
		);
	}

	// Everything inside the popup for one hook: the head, then the three parts, one visible at a time. A run's page,
	// the test send and the rules open in `.wh-sub` on top of them, each with a way back.
	function dialogHtml(hook, brains, tab) {
		var open = tab || firstTab(hook);
		function pane(name, html) {
			return (
				'<div class="whPane" data-pane="' +
				name +
				'"' +
				(open === name ? '' : ' style="display:none"') +
				'>' +
				html +
				'</div>'
			);
		}
		return (
			'<div class="wh-dhead">' +
			headHtml(hook, open) +
			'</div><div class="wh-dbody"><div class="wh-main">' +
			pane('cfg', configPaneHtml(hook, brains)) +
			pane('ev', eventsPaneHtml(hook)) +
			pane('health', '<div class="whHealthHost"></div>') +
			'</div><div class="wh-sub" hidden></div></div>'
		);
	}

	// The real test send (spec §12): the owner's own body, the list of what each action would do, then the send.
	function testPanelHtml() {
		return (
			backButton('wh.back_cfg') +
			subTitle('wh.test') +
			'<div class="wh-hint">' +
			esc(tw('wh.test_hint')) +
			'</div><textarea class="whTestBody wh-code" spellcheck="false">' +
			esc('{"test": true}') +
			'</textarea><div class="wh-acts"><button type="button" class="wh-btn whTestPreview">' +
			esc(tw('wh.test_preview')) +
			'</button><button type="button" class="wh-btn pri whTestGo" disabled>' +
			esc(tw('wh.test_go')) +
			'</button></div><div class="whTestOut"></div>'
		);
	}

	// Shown once after create or rotate: the key, and a ready curl line to try the hook with.
	var SAMPLE_BODY = '{"name":"Lan","phone":"0901"}';
	function secretHtml(url, token) {
		var curl =
			"curl -X POST '" +
			url +
			"' -H 'Authorization: Bearer " +
			token +
			"' -H 'Content-Type: application/json' -d '" +
			SAMPLE_BODY +
			"'";
		function mono(text) {
			return '<div class="wh-mono"><code>' + esc(text) + '</code></div>';
		}
		return (
			'<div class="wh-secret"><b>' +
			esc(tw('wh.secret_head')) +
			'</b><br>' +
			esc(tw('wh.secret_body')) +
			mono(token) +
			'<div class="wh-hint">' +
			esc(tw('wh.secret_curl')) +
			'</div>' +
			mono(curl) +
			'<button type="button" class="wh-btn sm whCopyCurl">' +
			ic('copy') +
			' ' +
			esc(tw('wh.copy_curl')) +
			'</button></div>'
		);
	}

	// ---- pickers: workflows and tools, each with a search box ----

	// Matching ignores case and Vietnamese accents, so "cham soc" finds "Chăm sóc".
	function fold(text) {
		return String(text == null ? '' : text)
			.normalize('NFD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/[\u0111\u0110]/g, 'd')
			.toLowerCase();
	}
	function searchWords(query) {
		return fold(query).split(/\s+/).filter(Boolean);
	}
	function holdsAll(haystack, wanted) {
		return wanted.every(function (word) {
			return haystack.indexOf(word) !== -1;
		});
	}
	// The workflows whose name or slug contains every word of the query, kept in their original order.
	function filterWorkflows(wfs, query) {
		var wanted = searchWords(query);
		return (wfs || []).filter(function (wf) {
			var spaced = String(wf.slug || '').replace(/[-_]+/g, ' ');
			return holdsAll(fold((wf.name || '') + ' ' + (wf.slug || '')) + ' ' + fold(spaced), wanted);
		});
	}
	function filterTools(tools, query) {
		var wanted = searchWords(query);
		return (tools || []).filter(function (tool) {
			var spaced = String(tool.name).replace(/[-_.]+/g, ' ');
			return holdsAll(fold(tool.name + ' ' + spaced + ' ' + (tool.description || '')), wanted);
		});
	}
	function option(value, label, selected) {
		return (
			'<option value="' +
			esc(value) +
			'"' +
			(selected ? ' selected' : '') +
			'>' +
			esc(label) +
			'</option>'
		);
	}
	function blankOption(flags, key) {
		return '<option value=""' + flags + '>' + esc(tw(key)) + '</option>';
	}
	// The workflow <option>s: the matches, with the chosen one kept selected while it still matches.
	function workflowOptionsHtml(wfs, query, chosen) {
		if (!(wfs || []).length) return blankOption('', 'wh.no_workflow');
		var hits = filterWorkflows(wfs, query);
		if (!hits.length) return blankOption(' disabled selected', 'wh.wf_no_match');
		return hits
			.map(function (wf) {
				return option(wf.slug, wf.name || wf.slug, wf.slug === chosen);
			})
			.join('');
	}

	// A hook can run ONE tool directly, without AI. The list is what the server offers for the brain and the level.
	// The arguments are a JSON template ({{payload}}, {{payload.a.b}}) that the server fills value by value, never by
	// pasting raw text.
	function toolOptionsHtml(tools, query, chosen) {
		var list = (tools || []).slice();
		// A saved tool the server no longer lists stays visible, so saving another field does not drop it silently.
		if (
			chosen &&
			!list.some(function (tool) {
				return tool.name === chosen;
			})
		) {
			list.unshift({ name: chosen, description: '' });
		}
		var hits = filterTools(list, query);
		if (!list.length) return blankOption('', 'wh.tool_none');
		if (!hits.length) return blankOption(' disabled selected', 'wh.tool_no_match');
		var prompt = chosen ? '' : blankOption(' selected disabled', 'wh.tool_pick');
		return (
			prompt +
			hits
				.map(function (tool) {
					return option(tool.name, tool.name, tool.name === chosen);
				})
				.join('')
		);
	}
	// A first template from the tool's parameters: the required ones (all of them when none is required), empty.
	function argsSkeleton(tool) {
		var params = (tool && tool.params) || [];
		var required = params.filter(function (p) {
			return p.required;
		});
		var blank = {};
		(required.length ? required : params).forEach(function (p) {
			blank[p.name] = '';
		});
		return Object.keys(blank).length ? prettyJson(blank) : '{}';
	}
	// What "Try" shows: the arguments filled from the sample, then, after "Run it", the tool's own answer.
	function tryHtml(reply) {
		if (!reply || !reply.ok) {
			var problem =
				reply && reply.error === 'no_sample'
					? tw('wh.tool_no_sample')
					: (reply && reply.error) || tw('wh.save_err');
			return '<div class="wh-warn">' + esc(problem) + '</div>';
		}
		function label(inner) {
			return '<div class="wh-lbl">' + inner + '</div>';
		}
		function block(text) {
			return '<pre class="wh-code wh-tryargs">' + esc(text) + '</pre>';
		}
		var html =
			label(esc(tw(reply.source === 'last' ? 'wh.tool_filled_last' : 'wh.tool_filled'))) +
			block(prettyJson(reply.args));
		if (reply.status) {
			var good = reply.status === 'completed';
			html += label(
				ic(good ? 'check' : 'triangle-alert') +
					' ' +
					esc(tw(BRANCH_KEY[reply.status] || 'wh.br_failed')),
			);
			if (reply.result || reply.detail) html += block(reply.result || reply.detail);
		}
		return html;
	}

	function searchBox(id, placeholderKey, controls, extra) {
		var placeholder = esc(tw(placeholderKey));
		return (
			'<input type="search" id="' +
			id +
			'" class="wh-wfq" autocomplete="off" spellcheck="false" placeholder="' +
			placeholder +
			'" aria-label="' +
			placeholder +
			'" aria-controls="' +
			controls +
			'"' +
			extra +
			'>'
		);
	}
	function toolFieldsHtml(hook) {
		var args =
			hook.tool_args && Object.keys(hook.tool_args).length ? prettyJson(hook.tool_args) : '';
		var picker =
			'<div class="wh-fld" id="whToolWrap"><label for="whTool">' +
			esc(tw('wh.tool')) +
			'</label>' +
			searchBox('whToolQ', 'wh.tool_search_ph', 'whTool', '') +
			'<select id="whTool" data-chosen="' +
			esc(hook.tool || '') +
			'"></select><span id="whToolDesc" class="wh-wfcount"></span></div>';
		var tryButtons =
			'<div class="wf-actions"><button type="button" class="wh-btn wh-tryb" id="whTry">' +
			ic('eye') +
			' ' +
			esc(tw('wh.tool_try')) +
			'</button><button type="button" class="wh-btn pri wh-tryb" id="whTryRun" hidden>' +
			ic('play') +
			' ' +
			esc(tw('wh.tool_run')) +
			'</button></div><div id="whTryOut" aria-live="polite"></div>';
		return (
			picker +
			'<div class="wh-fld" id="whArgsWrap"><div class="wh-lblrow"><label for="whArgs">' +
			esc(tw('wh.tool_args')) +
			'</label>' +
			infoBtn() +
			'</div>' +
			infoBody(esc(tw('wh.tool_args_info'))) +
			'<textarea id="whArgs" class="wh-code" spellcheck="false" placeholder="' +
			esc(tw('wh.tool_args_ph')) +
			'">' +
			esc(args) +
			'</textarea><label for="whSampleT">' +
			esc(tw('wh.tool_sample')) +
			'</label><textarea id="whSampleT" class="wh-code" spellcheck="false" placeholder="' +
			esc(tw('wh.tool_sample_ph')) +
			'"></textarea>' +
			tryButtons +
			'</div>'
		);
	}

	// ---- the create form and the edit panel ----

	function hookTarget(hook) {
		return hook.target === 'task' || hook.target === 'tool' ? hook.target : 'workflow';
	}
	function hookLevel(hook) {
		return LEVEL_KEY[hook.level] ? hook.level : 'full';
	}
	var TARGETS = [
		['workflow', 'wh.target_wf'],
		['task', 'wh.target_task'],
		['tool', 'wh.target_tool'],
	];
	var LEVELS = ['suggest', 'auto', 'full'].map(function (level) {
		return [level, LEVEL_KEY[level]];
	});
	function segmentRow(id, attr, choices, picked) {
		var buttons = choices
			.map(function (entry) {
				return (
					'<button type="button" class="wh-segb' +
					(entry[0] === picked ? ' on' : '') +
					'" data-' +
					attr +
					'="' +
					entry[0] +
					'">' +
					esc(tw(entry[1])) +
					'</button>'
				);
			})
			.join('');
		return '<div class="wh-seg" id="' + id + '">' + buttons + '</div>';
	}
	// The fields shared by the create form and the edit panel: name, what runs (a workflow, a written job or a tool),
	// its text, the level. `hook` prefills them when editing; a new hook starts on a workflow at full level.
	function fieldsHtml(hook, brainHtml) {
		hook = hook || {};
		var target = hookTarget(hook);
		return (
			'<div class="wh-fld"><label for="whName">' +
			esc(tw('wh.name')) +
			'</label><input id="whName" placeholder="' +
			esc(tw('wh.name_ph')) +
			'" value="' +
			esc(hook.name || '') +
			'"></div>' +
			(brainHtml || '') +
			'<div class="wh-fld"><label>' +
			esc(tw('wh.target')) +
			'</label>' +
			segmentRow('whTarget', 't', TARGETS, target) +
			'</div><div class="wh-fld" id="whWfWrap"><label for="whWorkflow">' +
			esc(tw('wh.workflow')) +
			'</label>' +
			searchBox('whWfQ', 'wh.wf_search_ph', 'whWorkflow', ' hidden') +
			'<select id="whWorkflow"></select><span id="whWfCount" class="wh-wfcount" aria-live="polite"></span></div>' +
			toolFieldsHtml(hook) +
			'<div class="wh-fld" id="whTextWrap"><label id="whTextLabel" for="whText">' +
			esc(tw(target === 'task' ? 'wh.text_task' : 'wh.text_wf')) +
			'</label><textarea id="whText" maxlength="' +
			WH_TEXT_MAX +
			'" placeholder="' +
			esc(tw('wh.text_ph')) +
			'">' +
			esc(hook.text || '') +
			'</textarea></div><div class="wh-fld"><label>' +
			esc(tw('wh.level')) +
			'</label>' +
			segmentRow('whLevel', 'l', LEVELS, hookLevel(hook)) +
			'</div>'
		);
	}
	function saveRow(cancelClass, cancelId, messageAttrs) {
		return (
			'<div class="wh-acts"><button type="button" class="wh-btn pri" id="whSave">' +
			esc(tw('common.save')) +
			'</button><button type="button" class="wh-btn ghost ' +
			cancelClass +
			'"' +
			cancelId +
			'>' +
			esc(tw('common.cancel')) +
			'</button><span id="whMsg" class="wh-warn"' +
			messageAttrs +
			'></span></div>'
		);
	}

	// Asked for on 2026-11-15 ("thêm nút sửa cho webhook đi. Cài xong ko sửa đc"): name, what runs, its text and its
	// level open prefilled inside the popup, over the configuration, and save with the revision that was edited (a 409
	// says someone saved first). The address and its key do not change, so callers keep working; the brain does not
	// change here either.
	function editHtml(hook) {
		return (
			backButton('wh.back_cfg') +
			subTitle('wh.edit_title') +
			'<div id="whForm" class="wh-form">' +
			fieldsHtml(hook) +
			saveRow('whBack', '', ' role="status"') +
			'</div>'
		);
	}

	// The new-webhook form, drawn inside the popup.
	function formHtml(brains, current) {
		var choices = (brains || [])
			.map(function (b) {
				return option(b.path, b.label || b.name, b.path === current);
			})
			.join('');
		var brainField =
			'<div class="wh-fld"><label for="whBrain">' +
			esc(tw('wh.brain')) +
			'</label><select id="whBrain">' +
			choices +
			'</select></div>';
		return (
			'<div class="wh-dhead"><span class="wh-grab"></span><div class="wh-dtop"><div class="wh-dtitle"><h2 id="whDlgTitle">' +
			ic('webhook') +
			' ' +
			esc(tw('wh.add')) +
			'</h2></div><button type="button" class="wh-x whClose" aria-label="' +
			esc(tw('wh.close')) +
			'">' +
			ic('x') +
			'</button></div></div><div class="wh-dbody"><div id="whForm" class="wh-form">' +
			fieldsHtml(null, brainField) +
			saveRow('whClose', ' id="whCancel"', '') +
			'</div></div>'
		);
	}

	function pageHtml() {
		return (
			'<div class="wh-stats" id="whStats"></div><div id="whAlert"></div>' +
			'<div class="wh-bar"><div class="wh-seg" id="whViews"></div><span class="wh-sp"></span>' +
			infoBtn() +
			'<button type="button" class="wh-btn pri" id="whNew" aria-label="' +
			esc(tw('wh.add')) +
			'">' +
			ic('plus') +
			' <span class="wh-newl">' +
			esc(tw('wh.add')) +
			'</span></button></div>' +
			infoBody(esc(tw('wh.intro'))) +
			'<div id="whSecret"></div><div id="whList"></div>'
		);
	}

	// ---- talking to the server ----

	async function api(url, body) {
		try {
			var init;
			if (body !== undefined) {
				init = {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify(body),
				};
			}
			var res = await fetch(url, init);
			var data = await res.json();
			// The HTTP status rides along with the answer: on a save, 409 means someone else saved first.
			if (data && typeof data === 'object') data._status = res.status;
			return data;
		} catch (e) {
			return { ok: false, error: e.message };
		}
	}

	function toClipboard(text) {
		if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
		var scratch = document.createElement('textarea');
		scratch.value = text;
		document.body.appendChild(scratch);
		scratch.select();
		try {
			document.execCommand('copy');
		} catch (e) {
			// an older browser may refuse; there is nothing else to try
		}
		scratch.remove();
		return Promise.resolve();
	}

	// ---- the live page ----

	var mounted = null; // the page on screen: unmount() closes its popup and drops its keyboard listener

	function blankPopup() {
		return { id: '', tab: '', el: null, form: false };
	}

	function mount(box, opts) {
		if (!box) return;
		unmount();
		var options = opts || {};
		function brains() {
			return (options.brains && options.brains()) || [];
		}
		function current() {
			return (options.current && options.current()) || '';
		}

		var hooks = [];
		var view = 'all';
		var health = null;
		// The open popup: which hook, which tab, its element. Built once when it opens, never rebuilt until it closes.
		var popup = blankPopup();
		// What the create form or the edit panel is working on.
		var draft = {
			target: 'workflow',
			level: 'full',
			workflows: [],
			tools: [],
			toolsKey: '',
			hook: null,
		};
		var savedScroll = 0;
		var eventTicket = 0;

		box.classList.add('wh-root');
		box.innerHTML = pageHtml();
		function find(sel) {
			return box.querySelector(sel);
		}
		// The popup hangs off <body> so it sits above the app's top bar and rail; wh-root gives it the page's look.
		var modal = document.createElement('div');
		modal.className = 'wh-root wh-modal';
		modal.id = 'whModal';
		modal.hidden = true;
		document.body.appendChild(modal);
		function inModal(sel) {
			return modal.querySelector(sel);
		}

		function showSecret(hook, token) {
			var slot = find('#whSecret');
			slot.innerHTML = secretHtml(hook.url, token);
			var copyBtn = find('.whCopyCurl');
			if (!copyBtn) return;
			copyBtn.onclick = function () {
				var curlCode = slot.querySelectorAll('code')[1];
				toClipboard(curlCode ? curlCode.textContent : '').then(function () {
					copyBtn.textContent = tw('wh.copied');
				});
			};
		}

		// ---- the popup shell: opened once, closed only by the owner (X, the dimmed area, Esc) ----

		function openShell() {
			modal.innerHTML =
				'<div class="wh-scrim whClose"></div><div class="wh-dlg" role="dialog" aria-modal="true" aria-labelledby="whDlgTitle"></div>';
			modal.hidden = false;
			document.body.classList.add('wh-locked');
			popup.el = modal.querySelector('.wh-dlg');
			popup.back = document.activeElement;
			return popup.el;
		}
		function closeModal() {
			modal.hidden = true;
			modal.innerHTML = '';
			popup = blankPopup();
			document.body.classList.remove('wh-locked');
		}
		modal.addEventListener('click', function (ev) {
			var closer = ev.target.closest('.whClose');
			if (!closer || !modal.contains(closer)) return;
			var returnTo = popup.back;
			closeModal();
			if (returnTo && returnTo.focus) {
				try {
					returnTo.focus();
				} catch (e) {
					// the element that opened the popup has left the page
				}
			}
		});
		// Esc first steps back out of a run's page, and only then closes the popup.
		function onKey(ev) {
			if (ev.key !== 'Escape' || modal.hidden) return;
			var sub = inModal('.wh-sub');
			if (sub && !sub.hidden) return hideSub();
			closeModal();
		}
		document.addEventListener('keydown', onKey);
		mounted = { close: closeModal, key: onKey, modal: modal };

		function byId(id) {
			return hooks.filter(function (h) {
				return h.id === id;
			})[0];
		}

		// ---- the create form and the edit panel ----

		// Redraw the workflow picker from its search box; while a search is typed the counter says "n of total".
		function drawWorkflows() {
			var select = inModal('#whWorkflow');
			if (!select) return;
			var search = inModal('#whWfQ');
			var counter = inModal('#whWfCount');
			var query = search ? search.value : '';
			select.innerHTML = workflowOptionsHtml(draft.workflows, query, select.value);
			if (!counter) return;
			counter.textContent =
				query.trim() && draft.workflows.length
					? tw('wh.wf_count', {
							n: filterWorkflows(draft.workflows, query).length,
							total: draft.workflows.length,
						})
					: '';
		}
		// `brain` and `chosen` are given by the edit panel: the hook's own brain, its workflow already picked.
		async function loadWorkflows(brain, chosen) {
			var select = inModal('#whWorkflow');
			if (!select) return;
			var brainSelect = inModal('#whBrain');
			var forBrain =
				(typeof brain === 'string' && brain) || (brainSelect && brainSelect.value) || current();
			var answer = await api('/workflows?brain=' + encodeURIComponent(forBrain));
			if (!select.isConnected) return;
			var list = (answer && answer.workflows) || [];
			var search = inModal('#whWfQ');
			if (search) {
				search.value = '';
				search.hidden = list.length < 2;
			}
			var keep = typeof chosen === 'string' && chosen;
			// A workflow the brain no longer has stays listed, so saving another field does not drop it silently.
			if (
				keep &&
				!list.some(function (wf) {
					return wf.slug === chosen;
				})
			) {
				list = [{ slug: chosen, name: chosen }].concat(list);
			}
			draft.workflows = list;
			select.innerHTML = '';
			select.value = '';
			drawWorkflows();
			if (keep) select.value = chosen;
		}

		// The tool picker. Its list depends on the brain and the level, so it reloads when either changes.
		function formBrain() {
			if (draft.hook) return draft.hook.brain;
			var brainSelect = inModal('#whBrain');
			return (brainSelect && brainSelect.value) || current();
		}
		function describeTool() {
			var select = inModal('#whTool');
			var note = inModal('#whToolDesc');
			var picked = draft.tools.filter(function (tool) {
				return tool.name === select.value;
			})[0];
			if (note) note.textContent = picked ? picked.description : '';
		}
		function drawTools() {
			var select = inModal('#whTool');
			if (!select) return;
			var search = inModal('#whToolQ');
			select.innerHTML = toolOptionsHtml(
				draft.tools,
				search ? search.value : '',
				select.value || select.dataset.chosen || '',
			);
			describeTool();
		}
		async function loadTools() {
			var key = formBrain() + '|' + draft.level;
			if (draft.target !== 'tool' || key === draft.toolsKey) return;
			draft.toolsKey = key;
			var select = inModal('#whTool');
			var url =
				'/webhooks/tools?brain=' + encodeURIComponent(formBrain()) + '&level=' + draft.level;
			var answer = await api(url);
			if (!select || !select.isConnected) return;
			draft.tools = (answer && answer.tools) || [];
			drawTools();
		}

		function tryBody(pick) {
			return {
				id: draft.hook ? draft.hook.id : '',
				brain: formBrain(),
				level: draft.level,
				tool: pick('#whTool').value,
				tool_args: readArgs(pick('#whArgs').value),
				payload: pick('#whSampleT').value,
			};
		}
		// Try fills the arguments from the sample first; only then does "Run it" appear and send run: true.
		function wireTool(scope) {
			function pick(sel) {
				return scope.querySelector(sel);
			}
			var out = pick('#whTryOut');
			var runBtn = pick('#whTryRun');
			var toolSelect = pick('#whTool');
			var argsBox = pick('#whArgs');
			var toolSearch = pick('#whToolQ');
			function stale() {
				runBtn.hidden = true;
			}
			toolSearch.oninput = drawTools;
			toolSearch.onkeydown = function (ev) {
				if (ev.key !== 'Enter') return;
				ev.preventDefault();
				toolSelect.focus();
			};
			toolSelect.onchange = function () {
				toolSelect.dataset.chosen = toolSelect.value;
				describeTool();
				stale();
				if (argsBox.value.trim()) return;
				var tool = draft.tools.filter(function (t) {
					return t.name === toolSelect.value;
				})[0];
				argsBox.value = argsSkeleton(tool);
			};
			argsBox.oninput = stale;
			pick('#whSampleT').oninput = stale;
			pick('#whTry').onclick = async function () {
				var body = tryBody(pick);
				var problem = !body.tool ? 'wh.need_tool' : !body.tool_args ? 'wh.tool_bad_json' : '';
				if (problem) {
					out.innerHTML = tryHtml({ error: tw(problem) });
					return;
				}
				var reply = await api('/webhooks/tool_try', body);
				out.innerHTML = tryHtml(reply);
				runBtn.hidden = !(reply && reply.ok);
			};
			runBtn.onclick = async function () {
				runBtn.disabled = true;
				var reply = await api('/webhooks/tool_try', Object.assign(tryBody(pick), { run: true }));
				runBtn.disabled = false;
				runBtn.hidden = true;
				out.innerHTML = tryHtml(reply);
			};
		}

		// The tool and its template go into the body when the hook runs a tool; returns what to tell the owner, or ''.
		function attachTool(body, pick) {
			if (draft.target !== 'tool') return '';
			body.tool = pick('#whTool').value;
			body.tool_args = readArgs(pick('#whArgs').value);
			if (!body.tool) return tw('wh.need_tool');
			return body.tool_args ? '' : tw('wh.tool_bad_json');
		}
		// Read the shared fields into `body`, for create and for edit alike; returns what is missing, or ''.
		function readForm(pick, body) {
			body.name = pick('#whName').value.trim();
			body.target = draft.target;
			body.level = draft.level;
			body.workflow = draft.target === 'workflow' ? pick('#whWorkflow').value : '';
			body.text = pick('#whText').value.trim();
			if (!body.name) return tw('wh.need_name');
			var toolProblem = attachTool(body, pick);
			if (toolProblem) return toolProblem;
			if (draft.target === 'workflow' && draft.workflows.length && !body.workflow) {
				return tw('wh.need_workflow');
			}
			return '';
		}
		function say(pick, text) {
			pick('#whMsg').textContent = text;
		}

		var SEGMENTS = [
			['#whTarget', 't', 'target'],
			['#whLevel', 'l', 'level'],
		];
		// The target and level buttons and the workflow search, in whichever of the two forms is open.
		function wireFields(scope) {
			SEGMENTS.forEach(function (seg) {
				scope.querySelectorAll(seg[0] + ' .wh-segb').forEach(function (btn) {
					btn.onclick = function () {
						draft[seg[2]] = btn.dataset[seg[1]];
						syncForm();
					};
				});
			});
			draft.toolsKey = '';
			wireTool(scope);
			var search = scope.querySelector('#whWfQ');
			search.oninput = drawWorkflows;
			// Enter in the search keeps the first match chosen rather than submitting anything.
			search.onkeydown = function (ev) {
				if (ev.key !== 'Enter') return;
				ev.preventDefault();
				scope.querySelector('#whWorkflow').focus();
			};
		}
		function showIf(sel, visible) {
			inModal(sel).style.display = visible ? '' : 'none';
		}
		function syncForm() {
			SEGMENTS.forEach(function (seg) {
				modal.querySelectorAll(seg[0] + ' .wh-segb').forEach(function (btn) {
					btn.classList.toggle('on', btn.dataset[seg[1]] === draft[seg[2]]);
				});
			});
			var runsTool = draft.target === 'tool';
			showIf('#whWfWrap', draft.target === 'workflow');
			showIf('#whToolWrap', runsTool);
			showIf('#whArgsWrap', runsTool);
			showIf('#whTextWrap', !runsTool);
			inModal('#whTextLabel').textContent = tw(
				draft.target === 'workflow' ? 'wh.text_wf' : 'wh.text_task',
			);
			loadTools();
		}

		function openForm() {
			var dlg = openShell();
			popup.form = true;
			dlg.innerHTML = formHtml(brains(), current());
			draft.target = 'workflow';
			draft.level = 'full';
			draft.hook = null;
			function pick(sel) {
				return dlg.querySelector(sel);
			}
			wireFields(dlg);
			pick('#whBrain').onchange = function () {
				loadWorkflows();
				loadTools();
			};
			pick('#whSave').onclick = async function () {
				var body = { brain: pick('#whBrain').value };
				var problem = readForm(pick, body);
				if (problem) return say(pick, problem);
				var reply = await api('/webhooks', body);
				if (!reply.ok) return say(pick, reply.error || tw('wh.save_err'));
				closeModal();
				showSecret(reply.hook, reply.token);
				load();
			};
			syncForm();
			loadWorkflows();
			pick('#whName').focus();
		}
		find('#whNew').onclick = openForm;

		function openEditor(hook) {
			var host = showSub(editHtml(hook));
			host.querySelectorAll('.whBack').forEach(function (btn) {
				btn.onclick = hideSub;
			});
			draft.target = hookTarget(hook);
			draft.level = hookLevel(hook);
			draft.hook = hook;
			function pick(sel) {
				return host.querySelector(sel);
			}
			wireFields(host);
			syncForm();
			loadWorkflows(hook.brain, hook.workflow || '');
			pick('#whSave').onclick = async function () {
				var body = { id: hook.id, revision: hook.revision };
				var problem = readForm(pick, body);
				if (problem) return say(pick, problem);
				var saveBtn = pick('#whSave');
				saveBtn.disabled = true;
				var reply = await api('/webhooks/update', body);
				saveBtn.disabled = false;
				if (reply._status === 409) return say(pick, reply.error || tw('wh.conflict'));
				if (!reply.ok) return say(pick, reply.error || tw('wh.save_err'));
				hideSub();
				refreshSoon();
			};
			pick('#whName').focus();
		}

		// ---- the hook popup ----

		function openHook(id, tab) {
			var hook = byId(id);
			if (!hook) return;
			var dlg = openShell();
			popup.id = id;
			popup.tab = tab || firstTab(hook);
			dlg.innerHTML = dialogHtml(hook, brains(), popup.tab);
			wireTabs();
			wireConfig(hook);
			wireEvents(hook);
			if (popup.tab === 'health') showHealth(hook);
			var closer = dlg.querySelector('.wh-x');
			if (closer) closer.focus();
		}
		// Only classes and visibility change here: the popup is never rebuilt for a tab.
		function switchTab(tab) {
			var hook = byId(popup.id);
			if (!hook || !popup.el) return;
			popup.tab = tab;
			hideSub();
			popup.el.querySelectorAll('.whTab').forEach(function (btn) {
				btn.classList.toggle('sel', btn.dataset.tab === tab);
			});
			popup.el.querySelectorAll('.whPane').forEach(function (part) {
				part.style.display = part.dataset.pane === tab ? '' : 'none';
			});
			popup.el.querySelector('.wh-dbody').scrollTop = 0;
			if (tab === 'health') showHealth(hook);
		}
		function wireTabs() {
			popup.el.querySelectorAll('.whTab').forEach(function (btn) {
				btn.onclick = function () {
					switchTab(btn.dataset.tab);
				};
			});
		}
		async function showHealth(hook) {
			var answer = await api('/webhooks/health?hook=' + encodeURIComponent(hook.id));
			var host = popup.el && popup.el.querySelector('.whHealthHost');
			if (!host) return;
			host.innerHTML = answer && answer.ok ? healthHtml(answer.health) : esc(errText(answer));
		}

		// A run's page, the test send and the rules open over the parts. Back (or Esc) returns the owner to the same
		// scroll position they left.
		function popupParts() {
			return {
				body: popup.el.querySelector('.wh-dbody'),
				main: popup.el.querySelector('.wh-main'),
				sub: popup.el.querySelector('.wh-sub'),
			};
		}
		function showSub(html) {
			var parts = popupParts();
			savedScroll = parts.body.scrollTop;
			parts.sub.innerHTML = html;
			parts.sub.hidden = false;
			parts.main.hidden = true;
			parts.body.scrollTop = 0;
			var back = parts.sub.querySelector('.whBack');
			if (back) back.onclick = hideSub;
			return parts.sub;
		}
		function hideSub() {
			if (!popup.el) return;
			var parts = popupParts();
			if (!parts.sub || parts.sub.hidden) return;
			parts.sub.hidden = true;
			parts.sub.innerHTML = '';
			parts.main.hidden = false;
			parts.body.scrollTop = savedScroll;
		}

		// After an action: reload the list, then redraw the open popup in place (head, configuration, first page of runs).
		function refreshSoon(ms) {
			setTimeout(function () {
				load(true);
			}, ms || 0);
		}
		function refreshOpen() {
			var hook = byId(popup.id);
			if (!hook || !popup.el || popup.form) return;
			var head = popup.el.querySelector('.wh-dhead');
			head.innerHTML = headHtml(hook, popup.tab);
			wireTabs();
			popup.el.querySelector('.whPane[data-pane="cfg"]').innerHTML = configPaneHtml(hook, brains());
			wireConfig(hook);
			if (popup.events) popup.events.reload();
		}

		function wireConfig(hook) {
			var pane = popup.el.querySelector('.whPane[data-pane="cfg"]');
			function on(sel, handler) {
				pane.querySelector(sel).onclick = handler;
			}
			on('.whCopy', function (ev) {
				var btn = ev.currentTarget;
				toClipboard(hook.url).then(function () {
					btn.textContent = tw('wh.copied');
				});
			});
			on('.whToggle', async function () {
				if (hook.enabled && !confirm(tw('wh.turn_off_confirm'))) return;
				await api('/webhooks/update', { id: hook.id, enabled: !hook.enabled });
				refreshSoon();
			});
			on('.whPause', async function () {
				await api('/webhooks/pause', { id: hook.id, paused: !hook.paused });
				refreshSoon();
			});
			on('.whRotate', async function () {
				if (!confirm(tw('wh.rotate_confirm', { name: hook.name }))) return;
				var reply = await api('/webhooks/rotate', { id: hook.id });
				if (reply.ok) {
					closeModal();
					showSecret(reply.hook, reply.token);
				}
				load();
			});
			on('.whDel', async function () {
				if (!confirm(tw('wh.del_confirm', { name: hook.name }))) return;
				await api('/webhooks/delete', { id: hook.id });
				closeModal();
				load();
			});
			on('.whEdit', function () {
				openEditor(hook);
			});
			on('.whTest', function () {
				openTester(hook);
			});
			on('.whRules', function () {
				openRules(hook);
			});
		}

		function openTester(hook) {
			var host = showSub(testPanelHtml());
			var out = host.querySelector('.whTestOut');
			var sendBtn = host.querySelector('.whTestGo');
			var input = host.querySelector('.whTestBody');
			function payload() {
				return input.value;
			}
			// Editing the body after a preview makes the preview stale, so sending waits for a new one.
			input.oninput = function () {
				sendBtn.disabled = true;
			};
			host.querySelector('.whTestPreview').onclick = async function () {
				// Nothing leaves here: the server only lists what each action would do with this body.
				var preview = await api('/webhooks/test', { id: hook.id, payload: payload() });
				var fine = preview && preview.ok;
				out.innerHTML = fine ? simHtml(preview) + planHtml(preview.deliveries) : simHtml(preview);
				sendBtn.disabled = !fine;
			};
			sendBtn.onclick = async function () {
				if (!confirm(tw('wh.test_confirm'))) return;
				var reply = await api('/webhooks/test', { id: hook.id, payload: payload(), confirm: true });
				out.textContent = testText(reply);
				sendBtn.disabled = true;
				refreshSoon(4000);
			};
		}

		function openRules(hook) {
			var host = showSub(backButton('wh.back_cfg') + subTitle('wh.rules') + rulesPanelHtml(hook));
			var out = host.querySelector('.whSimOut');
			function text(sel) {
				return host.querySelector(sel).value;
			}
			function showProblem(message) {
				out.innerHTML = simHtml({ ok: false, error: message });
			}
			host.querySelector('.whSim').onclick = async function () {
				var rules = readRules(text('.whRulesTxt'));
				if (!rules.ok) return showProblem(tw('wh.rules_bad_json'));
				var body = { id: hook.id, rules: rules.rules, payload: text('.whSample') };
				out.innerHTML = simHtml(await api('/webhooks/simulate', body));
			};
			host.querySelector('.whRulesSave').onclick = async function () {
				var rules = readRules(text('.whRulesTxt'));
				var actions = readActions(text('.whActsTxt'));
				var verify = readRules(text('.whVerifyTxt'));
				if (!rules.ok || !actions.ok || !verify.ok) return showProblem(tw('wh.rules_bad_json'));
				var body = Object.assign(
					{ id: hook.id, rules: rules.rules, actions: actions.actions, verify: verify.rules },
					readSettings(host),
					{ revision: hook.revision },
				);
				var reply = await api('/webhooks/update', body);
				if (reply._status === 409) return showProblem(reply.error || tw('wh.conflict'));
				if (!reply.ok) {
					out.innerHTML = simHtml(reply);
					return;
				}
				out.textContent = tw('wh.rules_saved');
				refreshSoon(1200);
			};
		}

		// The bulk buttons under the runs: [button, confirm question or '', route, what to say when it worked, delay].
		var BULK = [
			[
				'.whRetryBlocked',
				'',
				'/webhooks/events/retry_blocked',
				function (reply) {
					return tw('wh.retried_n', { n: reply.queued });
				},
				2500,
			],
			[
				'.whCloseFailed',
				'wh.close_failed_confirm',
				'/webhooks/events/close_failed',
				function (reply) {
					return tw('wh.closed_n', { n: reply.closed });
				},
				1500,
			],
		];

		// The Events part: filter chips, search and dates, runs by day, older pages by keyset cursor, the bulk buttons.
		function wireEvents(hook) {
			var pane = popup.el.querySelector('.whPane[data-pane="ev"]');
			var rowsBox = pane.querySelector('.whLogRows');
			var moreBtn = pane.querySelector('.whMore');
			var queryBox = pane.querySelector('.whQ');
			var sinceBox = pane.querySelector('.whSince');
			var untilBox = pane.querySelector('.whUntil');
			var chips = pane.querySelectorAll('.whFilter');
			var cursor = '';
			var statusFilter = '';
			var seen = {};
			function remember(list) {
				(list || []).forEach(function (run) {
					seen[run.run_id || run.id] = run;
				});
			}
			remember(hook.history);
			function filterQuery() {
				var words = queryBox ? queryBox.value.trim() : '';
				var since = dateBoxSeconds(sinceBox, false);
				var until = dateBoxSeconds(untilBox, true);
				return (
					(words ? '&q=' + encodeURIComponent(words) : '') +
					(since ? '&since=' + since : '') +
					(until ? '&until=' + until : '')
				);
			}
			async function fetchPage(fromStart) {
				if (fromStart) cursor = '';
				var url =
					'/webhooks/events?hook=' +
					encodeURIComponent(hook.id) +
					'&limit=20' +
					(statusFilter ? '&status=' + encodeURIComponent(statusFilter) : '') +
					filterQuery() +
					(cursor ? '&before=' + encodeURIComponent(cursor) : '');
				var answer = await api(url);
				if (!answer || !answer.ok) {
					moreBtn.textContent = (answer && answer.error) || tw('wh.save_err');
					return;
				}
				var items = answer.items || [];
				remember(items);
				if (!cursor) rowsBox.innerHTML = items.length ? '' : emptyNote('wh.no_events');
				var dayLines = rowsBox.querySelectorAll('.wh-day');
				var lastDay = dayLines.length ? dayLines[dayLines.length - 1].dataset.day : '';
				var holder = document.createElement('div');
				holder.innerHTML = rowsHtml(items, lastDay);
				while (holder.firstChild) rowsBox.appendChild(holder.firstChild);
				cursor = answer.next || '';
				moreBtn.style.display = cursor ? '' : 'none';
			}
			function refilter() {
				fetchPage(true);
			}
			moreBtn.onclick = function () {
				fetchPage(false);
			};
			chips.forEach(function (chipBtn) {
				chipBtn.onclick = function () {
					chips.forEach(function (other) {
						other.classList.toggle('on', other === chipBtn);
					});
					statusFilter = chipBtn.dataset.f;
					refilter();
				};
			});
			[queryBox, sinceBox, untilBox].forEach(function (input) {
				if (input) input.onchange = refilter;
			});
			var datesBtn = pane.querySelector('.whDates');
			if (datesBtn) {
				datesBtn.onclick = function () {
					var row = pane.querySelector('.wh-dates');
					row.hidden = !row.hidden;
					datesBtn.setAttribute('aria-expanded', row.hidden ? 'false' : 'true');
				};
			}
			// A run opens on its own page inside the popup.
			rowsBox.addEventListener('click', function (ev) {
				var row = ev.target.closest('.whEvInfo');
				if (!row) return;
				openEvent(row, seen[row.dataset.ev] || { id: row.dataset.ev, status: row.dataset.st });
			});
			BULK.forEach(function (entry) {
				var btn = pane.querySelector(entry[0]);
				if (!btn) return;
				btn.onclick = async function () {
					if (entry[1] && !confirm(tw(entry[1]))) return;
					var reply = await api(entry[2], { hook: hook.id });
					btn.textContent = reply.ok ? entry[3](reply) : errText(reply);
					if (reply.ok) refreshSoon(entry[4]);
				};
			});
			// A refresh keeps the owner's filter: under a filter it reloads that filter's first page.
			popup.events = {
				reload: function () {
					if (statusFilter || filterQuery()) {
						fetchPage(true);
						return;
					}
					var fresh = byId(hook.id) || hook;
					var history = fresh.history || [];
					remember(history);
					rowsBox.innerHTML = history.length ? rowsHtml(history) : emptyNote('wh.no_events');
					cursor = '';
					moreBtn.style.display = '';
				},
			};
		}

		// One run: its page inside the popup first, then the server's detail (timeline, each action, body, replay).
		async function openEvent(row, run) {
			var sub = showSub(eventViewHtml(run, null));
			var ticket = ++eventTicket;
			wireEventActions(sub);
			var answer = await api('/webhooks/events/' + encodeURIComponent(row.dataset.ev));
			// While it loaded the owner went back or opened another run: this answer is no longer wanted.
			if (sub.hidden || ticket !== eventTicket || !sub.isConnected) return;
			var detailBox = sub.querySelector('.whEvDetail');
			detailBox.innerHTML = answer && answer.ok ? detailHtml(answer.event) : esc(errText(answer));
			wireDetail(detailBox);
			detailBox.querySelectorAll('.whApprove').forEach(function (btn) {
				btn.onclick = async function () {
					var data = btn.dataset;
					var body = { id: data.ev, action: data.act, decision: data.d };
					var reply = await api('/webhooks/events/approve', body);
					btn.textContent = reply.ok
						? tw(data.d === 'approve' ? 'wh.approved' : 'wh.rejected')
						: errText(reply);
					if (reply.ok) refreshSoon(2500);
				};
			});
		}

		// Retry, Mark done, Settle and Delete on one run. When one works the owner is taken back to a refreshed list.
		function wireEventActions(scope) {
			function finish() {
				hideSub();
				refreshSoon();
			}
			function each(sel, handler) {
				scope.querySelectorAll(sel).forEach(function (btn) {
					btn.onclick = function () {
						return handler(btn);
					};
				});
			}
			function settle(question, url, extra) {
				return async function (btn) {
					if (question && !confirm(tw(question))) return;
					var reply = await api(url, Object.assign({ id: btn.dataset.ev }, extra));
					if (reply.ok) finish();
					else btn.textContent = errText(reply);
				};
			}
			each('.whEvRetry', async function (btn) {
				if (!confirm(tw('wh.retry_confirm'))) return;
				var reply = await api('/webhooks/events/retry', { id: btn.dataset.ev });
				btn.textContent = reply.ok ? tw('wh.retry_sent') : errText(reply);
				if (reply.ok) setTimeout(finish, 1500);
			});
			each(
				'.whEvSettle',
				settle('wh.ev_settle_confirm', '/webhooks/events/resolve', {
					outcome: 'done',
					note: 'settled by the owner',
				}),
			);
			each('.whEvDel', settle('wh.ev_delete_confirm', '/webhooks/events/delete', {}));
			each('.whEvDone', settle('', '/webhooks/events/resolve', { outcome: 'done' }));
		}

		// The raw body (asks first; the server records the look) and "process again with the current setup".
		function wireDetail(box) {
			box.querySelectorAll('.whRaw').forEach(function (btn) {
				btn.onclick = async function () {
					if (!confirm(tw('wh.raw_confirm'))) return;
					var answer = await api(
						'/webhooks/events/' + encodeURIComponent(btn.dataset.ev) + '?raw=1',
					);
					var pre = btn.closest('.wh-payload').querySelector('.whPayload');
					if (answer && answer.ok) {
						pre.textContent = answer.event.payload || '';
						btn.remove();
					} else {
						btn.textContent = errText(answer);
					}
				};
			});
			box.querySelectorAll('.whReplay').forEach(function (btn) {
				btn.onclick = async function () {
					var out = box.querySelector('.whReplayOut');
					var preview = await api('/webhooks/events/replay', { id: btn.dataset.ev });
					if (preview && preview.ok) preview.id = btn.dataset.ev;
					out.innerHTML = replayHtml(preview);
					var go = out.querySelector('.whReplayGo');
					if (!go) return;
					// The confirm carries the revision that was previewed, so a changed hook is not replayed blindly.
					go.onclick = async function () {
						var body = { id: go.dataset.ev, confirm: true, revision: preview.revision };
						var reply = await api('/webhooks/events/replay', body);
						go.textContent = reply && reply.ok ? tw('wh.replay_sent') : errText(reply);
						if (reply && reply.ok) refreshSoon(2500);
					};
				};
			});
		}

		function drawList() {
			var list = find('#whList');
			if (!list) return;
			find('#whStats').innerHTML = statsHtml(hooks, health);
			find('#whAlert').innerHTML = alertHtml(hooks);
			find('#whViews').innerHTML = viewsHtml(hooks, view);
			list.innerHTML = listHtml(hooks, view);
		}
		box.addEventListener('click', function (ev) {
			var opener = ev.target.closest('.whOpen');
			if (opener) {
				openHook(opener.dataset.hook, opener.dataset.tab);
				return;
			}
			var viewBtn = ev.target.closest('.whView');
			if (!viewBtn) return;
			view = viewBtn.dataset.v;
			drawList();
		});

		async function load(keepOpen) {
			var answers = await Promise.all([api('/webhooks'), api('/webhooks/health')]);
			// The owner left the page while this was loading.
			if (!find('#whList')) return;
			hooks = (answers[0] && answers[0].hooks) || [];
			health = answers[1] && answers[1].ok ? answers[1].health : null;
			drawList();
			if (!keepOpen || !popup.id) return;
			if (byId(popup.id)) refreshOpen();
			else closeModal();
		}
		load();
	}

	function unmount() {
		if (!mounted) return;
		try {
			mounted.close();
		} catch (e) {
			// the page is already gone
		}
		document.removeEventListener('keydown', mounted.key);
		var shell = mounted.modal;
		if (shell && shell.parentNode) shell.parentNode.removeChild(shell);
		mounted = null;
	}

	var exported = {
		mount: mount,
		unmount: unmount,
		cardHtml: cardHtml,
		dialogHtml: dialogHtml,
		statsHtml: statsHtml,
		alertHtml: alertHtml,
		rowsHtml: rowsHtml,
		stripHtml: stripHtml,
		eventActionsHtml: eventActionsHtml,
		eventViewHtml: eventViewHtml,
		secretHtml: secretHtml,
		targetLine: targetLine,
		eventRowHtml: eventRowHtml,
		errText: errText,
		simHtml: simHtml,
		rulesPanelHtml: rulesPanelHtml,
		readRules: readRules,
		readActions: readActions,
		detailHtml: detailHtml,
		settingsHtml: settingsHtml,
		testText: testText,
		readSettings: readSettings,
		stateWord: stateWord,
		timelineHtml: timelineHtml,
		payloadHtml: payloadHtml,
		replayHtml: replayHtml,
		planHtml: planHtml,
		healthHtml: healthHtml,
		testPanelHtml: testPanelHtml,
		formHtml: formHtml,
		editHtml: editHtml,
		filterWorkflows: filterWorkflows,
		workflowOptionsHtml: workflowOptionsHtml,
		filterTools: filterTools,
		toolOptionsHtml: toolOptionsHtml,
		argsSkeleton: argsSkeleton,
		readArgs: readArgs,
		tryHtml: tryHtml,
	};
	if (typeof window !== 'undefined') window.NaotaWebhooks = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
