/* chat-resonance.js - the goal card shown under a chat message ("Naota đang hướng tới").

   The server appends a hidden marker to the message, shaped like the other NAOTA_* markers:
       <!-- NAOTA_RESONANCE: {"goal_id":"g_...","revision":1,"report":"outbox:12"} -->
   The marker only names the goal. What the card shows is always fetched fresh from GET /goals/{id}, so
   a reload, a reopened chat or a replayed message all show the goal as it is now, not as it was.

   The card asks two separate things:
     - whether Naota understood the request (fit), for the revision on screen;
     - whether the delivered output meets each criterion the owner reviews himself.
   Every button sends the revision (and artifact_ref) of the state that was loaded, never a guess. A card
   that is out of date gets a 409 and redraws itself from the new state. Saying nothing is not a yes.

   The pure helpers (tach, viewHtml, requestFor...) run under node for the tests. */
(function () {
	'use strict';

	var BLOCK_RE = /<!--\s*NAOTA_RESONANCE:\s*([\s\S]*?)\s*-->\s*/g;
	var own = Object.prototype.hasOwnProperty;
	var SAME_ORIGIN = { credentials: 'same-origin' };

	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch {
			return key;
		}
	}

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}

	// Small markup builders. Labels passed in are already translated.
	function block(cls, inner) { return '<div class="' + cls + '">' + inner + '</div>'; }
	function lineOf(cls, text) { return block(cls, esc(text)); }
	function labelHtml(text) { return lineOf('rs-label', text); }
	function listHtml(cls, items) { return '<ul class="' + cls + '">' + items + '</ul>'; }
	function noteHtml(note) { return note ? lineOf('rs-note', note) : ''; }
	function attr(name, value) { return ' data-' + name + '="' + esc(value) + '"'; }
	function actBtn(act, label, extra, cls) {
		var klass = cls ? 'rs-act ' + cls : 'rs-act';
		return '<button type="button" class="' + klass + '" data-act="' + act + '"' + (extra || '') + '>' +
			esc(label) + '</button>';
	}
	function toggleBtn(expand) {
		var how = expand ? 'expand" aria-expanded="false">' : 'collapse" aria-expanded="true">';
		var label = expand ? tw('resonance.btn_expand') : tw('resonance.btn_collapse');
		return '<button type="button" class="rs-tog" data-tog="' + how + esc(label) + '</button>';
	}

	function parseJson(raw) {
		try { return JSON.parse(raw); } catch { return null; }
	}

	/* Pull every NAOTA_RESONANCE marker out of a message. The cleaned text never keeps a marker, even a
	   broken one, so it can not leak onto the screen or be read aloud. */
	function splitBlocks(text) {
		var found = [];
		var clean = String(text == null ? '' : text).replace(BLOCK_RE, function (whole, json) {
			var meta = parseJson(json);
			if (meta && typeof meta === 'object' && typeof meta.goal_id === 'string' && meta.goal_id) {
				found.push({
					goal_id: meta.goal_id,
					revision: Number(meta.revision) || 0,
					report: String(meta.report || ''),
				});
			}
			return '';
		});
		return { clean: clean.trim(), cards: found };
	}

	/* Which dictionary label describes the goal right now: by status, then pause, then the block reason
	   the server reported, then the run state. */
	var DONE_KEYS = {
		succeeded: 'resonance.st_succeeded',
		cancelled: 'resonance.st_cancelled',
		failed: 'resonance.st_failed',
	};
	var RUN_KEYS = { running: 'resonance.st_running', blocked: 'resonance.st_blocked' };
	var KNOWN_BLOCKS = [
		// core gates
		'human_confirmation', 'fit_rejected', 'guard', 'guard_unknown', 'budget', 'discovery_done', 'healthy',
		'scheduled', 'feature_off', 'engine_blocked',
		// per-assistant gate (A1)
		'unassigned', 'agent_off', 'agent_missing', 'agent_retired', 'agent_changed', 'agent_unknown',
		// adaptive heartbeat (A2)
		'stalled', 'source_drift', 'handoff',
		// write scope granted by the owner (A4)
		'scope_pending', 'scope_denied', 'grant_revoked', 'grant_missing', 'path_rejected', 'publish_settling',
		// maker plus reviewer team (A5)
		'review_pending', 'review_changes', 'review_retry', 'review_rounds', 'review_unknown', 'review_input',
		'review_engine', 'budget_maker', 'budget_reviewer', 'reviewer_off', 'reviewer_missing', 'reviewer_retired',
		'prepare_error',
	];

	function stateKey(goal) {
		if (own.call(DONE_KEYS, goal.status)) return DONE_KEYS[goal.status];
		if (goal.paused) return 'resonance.st_paused';
		var reason = String(goal.block_reason || '');
		if (KNOWN_BLOCKS.indexOf(reason) >= 0) return 'resonance.st_' + reason;
		return own.call(RUN_KEYS, goal.run_state) ? RUN_KEYS[goal.run_state] : 'resonance.st_working';
	}

	/* Labels for the reason a goal woke up (A2). An unknown code reads like a routine review, so a raw
	   code never reaches the screen. */
	var WAKE_KEYS = {
		created: 'resonance.wake.created', revised: 'resonance.wake.revised',
		assigned: 'resonance.wake.assigned', feedback: 'resonance.wake.feedback',
		user_schedule: 'resonance.wake.user_schedule', user_retry: 'resonance.wake.user_retry',
		retry_not_met: 'resonance.wake.retry_not_met', error_retry: 'resonance.wake.error_retry',
		recovery: 'resonance.wake.recovery', action_recovery: 'resonance.wake.recovery',
		handoff_wait: 'resonance.wake.handoff_wait', handoff_done: 'resonance.wake.handoff_done',
		resumed: 'resonance.wake.resumed', agent_enabled: 'resonance.wake.agent_enabled',
		agent_recheck: 'resonance.wake.agent_recheck', agent_changed: 'resonance.wake.agent_changed',
		guard_recheck: 'resonance.wake.guard_recheck', review: 'resonance.wake.review',
		deadline: 'resonance.wake.deadline', drift_recheck: 'resonance.wake.drift_recheck',
		guard_observe: 'resonance.wake.guard_observe',
		// A3: trying a new method when stuck, then the run that uses what was learned
		method_trial: 'resonance.wake.method_trial', method_followup: 'resonance.wake.method_followup',
		trial_recovery: 'resonance.wake.recovery',
		// A4: the owner just granted a write scope
		scope_granted: 'resonance.wake.scope_granted',
		// A5: reviewer turns and fix-up turns
		review_due: 'resonance.wake.review_due', review_retry: 'resonance.wake.review_retry',
		review_changes: 'resonance.wake.review_changes', review_done: 'resonance.wake.review_done',
		review_recheck: 'resonance.wake.review_recheck', team_detached: 'resonance.wake.team_detached',
		prepare_recheck: 'resonance.wake.prepare_recheck',
	};

	/* A3: the "learned method" line, keyed by the lesson status of the current revision. */
	var LESSON_KEYS = {
		trial_pending: 'resonance.a3_learn_pending', trialing: 'resonance.a3_learn_trialing',
		active: 'resonance.a3_learn_active', rejected: 'resonance.a3_learn_kept',
		unknown: 'resonance.a3_learn_kept', skipped: 'resonance.a3_learn_skipped',
		dismissed: 'resonance.a3_learn_dismissed', revoked: 'resonance.a3_learn_revoked',
	};
	var SKIPPED_KEYS = {
		budget: 'resonance.a3_skip_budget', no_holdout: 'resonance.a3_skip_no_holdout',
		untestable: 'resonance.a3_skip_untestable', new_feedback: 'resonance.a3_skip_new_feedback',
	};

	function learnHtml(goal) {
		var lesson = goal.learning;
		if (!lesson || !own.call(LESSON_KEYS, lesson.status)) return '';
		var live = goal.status === 'active';
		var text = esc(tw(LESSON_KEYS[lesson.status], { to: lesson.to_label || lesson.to || '' }));
		if (lesson.status === 'skipped') {
			var skipKey = own.call(SKIPPED_KEYS, lesson.reason) ? SKIPPED_KEYS[lesson.reason] : 'resonance.a3_skip_other';
			text += ' ' + esc(tw(skipKey));
		}
		if (live && lesson.status === 'active') {
			text += ' ' + actBtn('revert_method', tw('resonance.btn_revert_method'));
		}
		if (live && (lesson.status === 'trial_pending' || lesson.status === 'trialing')) {
			text += ' ' + actBtn('lesson_dismiss', tw('resonance.btn_lesson_dismiss'), attr('lesson', lesson.lesson_id));
		}
		return block('rs-line rs-learn', text);
	}

	/* A4: the write-permission line. It only displays what the store says. Allow sends exactly the request,
	   path, draft id and sha on screen; a stale card gets a 409 and redraws. Chat text never grants a scope. */
	function kb(bytes) { return (Math.round((Number(bytes) || 0) / 102.4) / 10).toLocaleString(); }

	var SCOPE_WARN_KEYS = { revoked: 'resonance.a4_scope_revoked', denied: 'resonance.a4_scope_denied' };

	function scopeHtml(goal) {
		var scope = goal.scope;
		if (!scope || goal.status !== 'active' || !scope.state) return '';
		if (scope.state === 'none' || scope.state === 'unknown') return '';
		var where = { path: '<code class="rs-path">' + esc(scope.path || '') + '</code>' };
		var out;
		if (scope.state === 'granted') {
			where.budget = goal.budget_calls || 0;
			out = block('rs-line rs-scope', tw('resonance.a4_scope_granted', where) + ' ' +
				actBtn('revoke_grant', tw('resonance.btn_revoke_grant')));
		} else if (scope.state === 'pending' && scope.request) {
			var draft = scope.draft;
			var choices = actBtn('approve_scope', tw('resonance.btn_approve_scope')) +
				actBtn('deny_scope', tw('resonance.btn_deny_scope')) +
				(draft ? actBtn('draft_preview', tw('resonance.btn_preview')) : '');
			var sizeNote = draft ? ' ' + esc(tw('resonance.a4_scope_draft', { kb: kb(draft.size) })) : '';
			out = block('rs-warn rs-scope', tw('resonance.a4_scope_ask', where) + sizeNote +
				'<span class="rs-btns">' + choices + '</span>');
		} else {
			var warnKey = own.call(SCOPE_WARN_KEYS, scope.state) ? SCOPE_WARN_KEYS[scope.state] : 'resonance.a4_scope_missing';
			out = block('rs-warn rs-scope', tw(warnKey, where));
		}
		if (scope.pending_publish) {
			out += lineOf('rs-line rs-muted', tw('resonance.a4_drafts_waiting', { n: scope.pending_publish }));
		}
		if (scope.conflict) out += lineOf('rs-warn', tw('resonance.a4_draft_conflict'));
		return out;
	}

	/* A3 lane P: the feedback row under a notice the host wrote (its marker carries an `outbox:` report). */
	var REASONS = ['too_long', 'too_often', 'unclear'];
	var REASON_KEYS = {
		too_long: 'resonance.react_too_long',
		too_often: 'resonance.react_too_often',
		unclear: 'resonance.react_unclear',
	};

	function reactHtml(current, open, note) {
		var state = current || {};
		var value = state.value || 'none';
		function pick(act, on, label, reason) {
			return '<button type="button" class="rs-react-b' + (on ? ' rs-on' : '') + '" data-ract="' + act + '"' +
				(reason ? ' data-reason="' + reason + '"' : '') + ' aria-pressed="' + on + '" title="' +
				esc(label) + '">' + esc(label) + '</button>';
		}
		var out = '<span class="rs-react-q">' + esc(tw('resonance.react_q')) + '</span>' +
			pick('up', value === 'up', tw('resonance.react_up')) +
			pick('down', value === 'down', tw('resonance.react_down'));
		if (open || value === 'down') {
			var why = REASONS.map(function (code) {
				return pick('reason', value === 'down' && state.reason === code, tw(REASON_KEYS[code]), code);
			});
			out += '<span class="rs-react-why">' + why.join('') + '</span>';
		}
		return out + noteHtml(note);
	}

	/* The request body for one click. The API sets exactly the value it is given; "clicking the lit button
	   again withdraws it" is a page rule, so the page sends `none` itself. A new click gets a new nonce. */
	function reactBody(current, act, reason, ctx, nonce) {
		var now = current || {};
		var where = ctx || {};
		var wasDown = now.value === 'down';
		var value;
		var why = '';
		if (act === 'up') {
			value = now.value === 'up' ? 'none' : 'up';
		} else if (act === 'reason') {
			value = wasDown && now.reason === reason ? 'none' : 'down';
			if (value === 'down') why = String(reason || '');
		} else {
			value = wasDown && !now.reason ? 'none' : 'down';
		}
		return {
			session_id: String(where.session_id || ''),
			report: String(where.report || ''),
			goal_id: String(where.goal_id || ''),
			value: value,
			reason: why,
			nonce: nonce || newNonce(),
		};
	}

	/* Only host-written notices (an `outbox:` report key) get the row; the server still checks the receipt. */
	var A3_REACT_ROW = false; // off on purpose, see attachCard()

	function isNotice(marker) { return /^outbox:[0-9]+$/.test(String((marker || {}).report || '')); }

	function getJson(url, init) {
		return fetch(url, init).then(function (resp) {
			return resp.json().then(function (body) {
				return { code: resp.status, j: body };
			});
		});
	}
	function postJson(url, payload) {
		return getJson(url, {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		});
	}
	function brainQuery() { return '?brain=' + encodeURIComponent(brain()); }
	function mount(msgEl, child) {
		(msgEl.querySelector('.bubble') || msgEl).appendChild(child);
	}
	function disableAll(root, selector) {
		Array.prototype.forEach.call(root.querySelectorAll(selector), function (b) {
			b.disabled = true;
		});
	}

	function drawReactRow(message, marker) {
		if (!isNotice(marker)) return null;
		if (message.querySelector('.rs-react[data-report="' + marker.report + '"]')) return null;
		var bar = document.createElement('div');
		bar.className = 'rs-react';
		bar.setAttribute('data-report', marker.report);
		bar.setAttribute('data-goal', marker.goal_id);
		// No session id: when the message is drawn, the open session may still be the previous one (the
		// assistant page just switched), and a wrong session makes the server refuse. The `outbox:` key
		// belongs to one message only, so the server finds the receipt from the key and the goal.
		bar._ctx = { session_id: '', report: marker.report, goal_id: marker.goal_id };
		bar._state = {};
		mount(message, bar);
		var ctx = bar._ctx;
		var query = brainQuery() + '&session_id=' + encodeURIComponent(ctx.session_id) +
			'&report=' + encodeURIComponent(ctx.report) + '&goal_id=' + encodeURIComponent(ctx.goal_id);
		getJson('/resonance/reactions' + query, SAME_ORIGIN)
			.then(function (answer) {
				if (answer.code !== 200) return bar.remove();
				bar._state = answer.j.reaction || {};
				bar.innerHTML = reactHtml(bar._state, false);
			})
			.catch(function () {
				bar.remove();
			});
		return bar;
	}

	function sendReact(bar, act, reason) {
		var body = reactBody(bar._state, act, reason, bar._ctx);
		if (act === 'down' && body.value === 'down') bar._open = true;
		disableAll(bar, 'button');
		postJson('/resonance/reactions' + brainQuery(), body)
			.then(function (answer) {
				if (answer.code !== 200) {
					bar.innerHTML = reactHtml(bar._state, bar._open, answer.j.error || tw('resonance.failed'));
					return;
				}
				bar._state = answer.j.reaction || {};
				var hint = answer.j.proposal ? tw('resonance.react_proposal') : '';
				bar.innerHTML = reactHtml(bar._state, bar._open && bar._state.value !== 'none', hint);
			})
			.catch(function () {
				bar.innerHTML = reactHtml(bar._state, bar._open, tw('resonance.failed'));
			});
	}

	function wakeLabel(reason) { return tw(own.call(WAKE_KEYS, reason) ? WAKE_KEYS[reason] : WAKE_KEYS.review); }

	var VERDICT_KEYS = { met: 'resonance.v_met', not_met: 'resonance.v_not_met' };
	function verdictKey(verdict) { return own.call(VERDICT_KEYS, verdict) ? VERDICT_KEYS[verdict] : 'resonance.v_unknown'; }

	function fmtTime(seconds) {
		if (!seconds) return '';
		try { return new Date(Number(seconds) * 1000).toLocaleString(); } catch { return ''; }
	}

	/* A5: the team lines. Display only; the store decides. The owner gets two buttons: turn the reviewer
	   back on (its own route, pinned to the reviewer's durable key) and drop the review requirement
	   (`team_detach`). Nothing here is a button for the agents. */
	var TEAM_BLOCKS = [
		'review_rounds', 'review_unknown', 'review_input', 'review_engine', 'budget_maker', 'budget_reviewer',
		'reviewer_off', 'reviewer_missing', 'reviewer_retired', 'source_drift',
	];

	function callsLeft(side) {
		var s = side || {};
		return Math.max(0, (s.cap || 0) - (s.used || 0));
	}

	function reviewVerdict(latest, team) {
		if (latest.verdict === 'pass') return tw('resonance.a5_v_pass');
		if (latest.verdict !== 'needs_changes') return tw('resonance.a5_v_unknown');
		return tw('resonance.a5_v_changes', { k: team.rounds_used || 0, max: team.max_rounds || 0 });
	}

	function teamHtml(goal) {
		var team = goal && goal.team;
		if (!team) return '';
		if (team.legacy) return lineOf('rs-line rs-muted rs-team', tw('resonance.a5_legacy'));
		if (team.status === 'detached') {
			// The upgrade removed a fixed reviewer: the goal waits for the owner, it does not settle itself.
			if (team.detached_by === 'host:review_removed') {
				return lineOf('rs-line rs-team rs-review-removed', tw('resonance.a5_removed_line'));
			}
			return lineOf('rs-line rs-muted rs-team', tw('resonance.a5_detached_line'));
		}
		var maker = (team.maker || {}).slug || '';
		var reviewer = (team.reviewer || {}).slug || '';
		var out = lineOf('rs-line rs-team', tw('resonance.a5_team', { maker: maker, reviewer: reviewer }));
		var latest = team.latest;
		if (latest) {
			out += lineOf('rs-line rs-team', tw('resonance.a5_reviewed', {
				sha: latest.sha8 || '',
				verdict: reviewVerdict(latest, team),
			}));
		}
		var live = goal.status === 'active';
		if (live && goal.block_reason === 'review_pending') {
			out += lineOf('rs-line rs-team', tw('resonance.a5_wait_review', { reviewer: reviewer }));
		} else if (live && goal.block_reason === 'review_changes') {
			out += lineOf('rs-line rs-team', tw('resonance.a5_wait_fix', { maker: maker }));
		}
		var calls = team.calls || {};
		out += lineOf('rs-line rs-muted rs-team', tw('resonance.a5_calls', {
			m: callsLeft(calls.maker),
			mc: (calls.maker || {}).cap || 0,
			r: callsLeft(calls.reviewer),
			rc: (calls.reviewer || {}).cap || 0,
		}));
		if (latest && latest.verdict === 'needs_changes' && ((latest.criteria || []).length || latest.fixes)) {
			var misses = (latest.criteria || []).filter(function (x) {
				return x && !x.ok && x.reason;
			});
			var items = misses.map(function (x) {
				return '<li>' + esc(x.reason) + '</li>';
			}).join('');
			out += '<details class="rs-details rs-team-fb"><summary>' + esc(tw('resonance.a5_fixes')) + '</summary>' +
				(items ? listHtml('rs-list', items) : '') + (latest.fixes ? lineOf('rs-line', latest.fixes) : '') +
				'</details>';
		}
		if (!live) return out;
		// The enable button carries the durable key of the reviewer on screen: the host only turns on that
		// exact agent if the goal still pins it, never a newer agent that took the same slug.
		var reviewerKey = (team.reviewer || {}).agent_key || '';
		var tools = '';
		if (goal.block_reason === 'reviewer_off' && reviewerKey) {
			tools += actBtn('reviewer_enable', tw('resonance.btn_reviewer_enable'), attr('key', reviewerKey));
		}
		if (TEAM_BLOCKS.indexOf(String(goal.block_reason || '')) >= 0) {
			tools += actBtn('team_detach', tw('resonance.btn_team_detach'));
		}
		return tools ? out + block('rs-btns rs-team-acts', tools) : out;
	}

	/* The card folds itself when nothing waits for an owner ANSWER. It opens fully only when the owner must
	   read and decide: the understanding is not confirmed yet, an output waits for review, a write scope is
	   requested, or a file was changed outside Naota. Operational trouble (paused, blocked, a broken
	   background engine, lost watch) does not need the whole list again: the folded card says it in one
	   warning line and keeps the one button that fixes it. */
	var QUIET_REASONS = ['', 'healthy', 'scheduled', 'discovery_done'];

	function awaitsVerdict(goal, c) {
		return !!(c && c.evaluator === 'human_confirmation' && goal.artifact_ref && c.verdict === 'unknown');
	}

	function needsOwner(g) {
		var goal = g || {};
		if (goal.status !== 'active') return false;
		if (goal.fit !== 'confirmed' || goal.source_drift) return true;
		if (goal.scope && goal.scope.state === 'pending' && goal.scope.request) return true;
		return (goal.criteria || []).some(function (c) {
			return awaitsVerdict(goal, c);
		});
	}

	function lostWatch(g) { return !!(g.observe && g.observe.state === 'lost'); }

	function hasTrouble(g) {
		if (g.status !== 'active') return false;
		if (g.paused || g.run_state === 'blocked' || lostWatch(g)) return true;
		return QUIET_REASONS.indexOf(String(g.block_reason || '')) < 0;
	}

	function headHtml(g, stateClass, tail) {
		return '<div class="rs-head"><span class="rs-title">' + esc(tw('resonance.card_title')) + '</span>' +
			'<span class="rs-state rs-' + esc(String(g.status || '')) + stateClass + '">' + esc(tw(stateKey(g))) +
			'</span>' + tail + '</div>';
	}

	/* The folded card: title, state, the understanding (two lines at most), a warning when something is
	   wrong, one line with the next run and the calls used, and the Show details button. */
	function foldedHtml(g, note) {
		var live = g.status === 'active';
		var trouble = hasTrouble(g);
		var stateText = tw(stateKey(g));
		var facts = [];
		if (g.next_wake && live && !g.paused) facts.push(tw('resonance.next_wake', { at: fmtTime(g.next_wake.at) }));
		if (g.budget_calls) facts.push(tw('resonance.budget', { used: g.calls_used || 0, total: g.budget_calls || 0 }));
		var fix = '';
		if (live && g.paused) fix = actBtn('resume', tw('resonance.btn_resume'), '', 'rs-primary');
		else if (live && g.block_reason === 'guard') fix = actBtn('resume', tw('resonance.btn_reopen'), '', 'rs-primary');
		var warning = '';
		if (trouble) warning = lostWatch(g) ? tw('resonance.observe_lost') : stateText;
		var fitBadge = g.fit === 'confirmed' && live
			? '<span class="rs-fit-ok">' + esc(tw('resonance.fit_confirmed')) + '</span>'
			: '';
		var factLine = facts.length ? '<span class="rs-muted">' + esc(facts.join(' · ')) + '</span>' : '';
		return headHtml(g, trouble ? ' rs-state-warn' : '', fitBadge) +
			lineOf('rs-understanding rs-clamp', g.understanding || tw('resonance.no_understanding')) +
			(warning && warning !== stateText ? lineOf('rs-warn', warning) : '') +
			block('rs-gon-foot', factLine + fix + toggleBtn(true)) + noteHtml(note);
	}

	function criteriaHtml(goal, live) {
		var rows = (goal.criteria || []).map(function (c) {
			var ask = '';
			if (live && awaitsVerdict(goal, c)) {
				ask = '<span class="rs-btns">' + actBtn('out_ok', tw('resonance.btn_out_ok'), attr('crit', c.id)) +
					actBtn('out_no', tw('resonance.btn_out_no'), attr('crit', c.id)) + '</span>';
			}
			var why = c.reason && c.verdict !== 'met' ? ' <span class="rs-reason">(' + esc(c.reason) + ')</span>' : '';
			return '<li class="rs-crit rs-v-' + esc(c.verdict || 'unknown') + '"><span class="rs-v">' +
				esc(tw(verdictKey(c.verdict))) + '</span> ' + esc(c.description || '') + why + ask + '</li>';
		}).join('');
		return rows ? labelHtml(tw('resonance.criteria')) + listHtml('rs-list', rows) : '';
	}

	var DIRECTIVE_KEYS = {
		deadline: 'resonance.dir_deadline',
		target: 'resonance.dir_target',
		constraint: 'resonance.dir_constraint',
		guard: 'resonance.dir_guard',
	};

	function directivesHtml(goal) {
		var rows = goal.directives.map(function (d) {
			var text = tw(DIRECTIVE_KEYS[d.field] || 'resonance.dir_target', { text: d.text });
			var dropIt = actBtn('drop', tw('resonance.btn_drop'), attr('field', d.field) + attr('key', d.key), 'rs-drop');
			return '<li class="rs-dir">' + esc(text) + ' ' + dropIt + '</li>';
		});
		return labelHtml(tw('resonance.directives')) + listHtml('rs-list', rows.join(''));
	}

	function controlsHtml(goal, asks) {
		var parts = [];
		var fitText = '';
		if (goal.fit === 'confirmed') fitText = tw('resonance.fit_confirmed');
		else if (goal.fit === 'rejected') fitText = tw('resonance.fit_rejected');
		if (fitText) parts.push('<span class="rs-fit">' + esc(fitText) + '</span>');
		// Once confirmed there is no second invitation to confirm; "not what I meant" stays to change course.
		if (goal.fit !== 'confirmed') parts.push(actBtn('fit_ok', tw('resonance.btn_fit_ok'), '', 'rs-primary'));
		parts.push(actBtn('fit_no', tw('resonance.btn_fit_no')));
		parts.push(goal.paused ? actBtn('resume', tw('resonance.btn_resume')) : actBtn('pause', tw('resonance.btn_pause')));
		if (goal.block_reason === 'guard') parts.push(actBtn('resume', tw('resonance.btn_reopen')));
		parts.push(actBtn('cancel', tw('resonance.btn_cancel'), '', 'rs-danger'));
		if (!asks) parts.push(toggleBtn(false));
		return block('rs-actions', parts.join(''));
	}

	function historyHtml(goal) {
		var runs = (goal.timeline || []).map(function (x) {
			var kind = x.kind === 'publish' ? tw('resonance.kind_publish') : tw('resonance.kind_work');
			var code = x.error_code ? ' (' + esc(x.error_code) + ')' : '';
			return '<li>' + esc(fmtTime(x.at)) + ' ' + esc(kind) + ': ' + esc(x.status) + code + '</li>';
		}).join('');
		var wakes = (goal.wakes_recent || []).slice().reverse().map(function (x) {
			var codes = (x.codes || []).length ? x.codes : [x.kind === 'observe' ? 'guard_observe' : 'review'];
			var model = tw(x.model_calls ? 'resonance.wake_model' : 'resonance.wake_no_model');
			return '<li>' + esc(fmtTime(x.at)) + ' · ' + esc(wakeLabel(codes[0])) + ' · ' + esc(model) + '</li>';
		}).join('');
		return '<details class="rs-details"><summary>' + esc(tw('resonance.details', { rev: goal.revision || 0 })) +
			'</summary>' + (runs ? listHtml('rs-list rs-timeline', runs) : '') +
			(wakes ? labelHtml(tw('resonance.wakes_recent')) + listHtml('rs-list rs-wakes', wakes) : '') + '</details>';
	}

	/* Card HTML from the GET /goals/{id} state. Pure: no DOM, no network. */
	function viewHtml(input, note, opts) {
		var goal = input || {};
		var open = !!(opts || {}).open;
		var asks = needsOwner(goal);
		if (!asks && !open) return foldedHtml(goal, note);
		var live = goal.status === 'active';
		var out = headHtml(goal, '', '') +
			lineOf('rs-understanding', goal.understanding || tw('resonance.no_understanding')) +
			criteriaHtml(goal, live);
		if (goal.deliverable) {
			out += '<div class="rs-line"><span class="rs-label">' + esc(tw('resonance.deliverable')) + '</span> ' +
				'<code class="rs-path">' + esc(goal.deliverable) + '</code></div>';
		}
		var assumed = goal.assumptions || [];
		if (assumed.length) {
			var said = assumed.map(function (a) {
				return '<li>' + esc(a) + '</li>';
			});
			out += labelHtml(tw('resonance.assumptions')) + listHtml('rs-list', said.join(''));
		}
		if (live && (goal.directives || []).length) out += directivesHtml(goal);
		if (goal.next_wake && live && !goal.paused) {
			var nextAt = tw('resonance.next_wake', { at: fmtTime(goal.next_wake.at) });
			out += lineOf('rs-line rs-muted', nextAt + ' (' + wakeLabel(goal.next_wake.code) + ')');
		}
		// A2: a file changed outside Naota, and the guard watch state (never shown as safe once it stopped).
		if (live && goal.source_drift) {
			out += lineOf('rs-warn', tw('resonance.drift', {
				path: goal.source_drift.path || '',
				at: goal.next_wake ? fmtTime(goal.next_wake.at) : '',
			}));
		}
		if (live && lostWatch(goal)) {
			out += lineOf('rs-warn', tw('resonance.observe_lost'));
		} else if (live && goal.observe && goal.observe.state === 'on' && goal.observe.next_at) {
			out += lineOf('rs-line rs-muted', tw('resonance.observe_on', { at: fmtTime(goal.observe.next_at) }));
		}
		out += scopeHtml(goal) + teamHtml(goal) + learnHtml(goal);
		out += lineOf('rs-line rs-muted', tw('resonance.budget', {
			used: goal.calls_used || 0,
			total: goal.budget_calls || 0,
		}));
		if (live) out += controlsHtml(goal, asks);
		else if (open) out += block('rs-actions', toggleBtn(false));
		return out + historyHtml(goal) + noteHtml(note);
	}

	/* `nonce` names ONE click: resending the same request reuses its key so the server records it once,
	   while a new click (even after the opposite answer) gets a fresh key and is always recorded. With no
	   nonce given, each built request counts as its own click. */
	function newNonce() { return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10); }

	var FEEDBACK_KINDS = {
		fit_ok: 'goal_fit_confirmed',
		fit_no: 'goal_fit_rejected',
		out_ok: 'outcome_accepted',
		out_no: 'outcome_rejected',
	};

	/* The request behind a button, built FROM THE LOADED STATE: revision, artifact_ref and criterion id all
	   belong to the version the user is looking at. Pure. */
	function requestFor(act, goal, critId, dir, nonce) {
		var token = nonce || newNonce();
		var base = '/goals/' + encodeURIComponent(goal.goal_id);
		var rev = Number(goal.revision) || 0;
		var extra = dir || {};
		var scope = goal.scope || {};
		var idem = goal.goal_id + ':' + rev + ':' + act + (critId ? ':' + critId : '') + ':' + String(token);
		switch (act) {
			case 'fit_ok':
			case 'fit_no':
				return {
					url: base + '/feedback',
					body: { kind: FEEDBACK_KINDS[act], expected_revision: rev, idempotency_key: idem },
				};
			case 'out_ok':
			case 'out_no':
				return {
					url: base + '/feedback',
					body: {
						kind: FEEDBACK_KINDS[act],
						expected_revision: rev,
						criterion_id: String(critId || ''),
						artifact_ref: String(goal.artifact_ref || ''),
						idempotency_key: idem,
					},
				};
			case 'lesson_dismiss':
				return {
					url: '/resonance/lessons/' + encodeURIComponent(String(extra.lesson || '')) + '/decision',
					body: { action: 'dismiss' },
				};
			case 'reviewer_enable': {
				// A5: send the durable key shown on the card; a stale card (other key) gets a 409 and redraws.
				var pinned = extra.key || ((goal.team || {}).reviewer || {}).agent_key || '';
				return { url: base + '/reviewer/enable', body: { agent_key: String(pinned), expected_revision: rev } };
			}
			case 'drop':
				return {
					url: base + '/commands',
					body: {
						command: 'drop_directive',
						expected_revision: rev,
						field: String(extra.field || ''),
						key: String(extra.key || ''),
					},
				};
			case 'approve_scope': {
				// A4: allow or refuse EXACTLY the request, path and draft (id, sha) on the card; stale gets 409.
				var draft = scope.draft || {};
				return {
					url: base + '/commands',
					body: {
						command: 'approve_scope',
						expected_revision: rev,
						request_id: String((scope.request || {}).id || ''),
						path: String(scope.path || ''),
						submission_id: String(draft.submission_id || ''),
						sha256: String(draft.sha256 || ''),
					},
				};
			}
			case 'deny_scope':
				return {
					url: base + '/commands',
					body: { command: 'deny_scope', expected_revision: rev, request_id: String((scope.request || {}).id || '') },
				};
			default:
				return { url: base + '/commands', body: { command: act, expected_revision: rev } };
		}
	}

	function brain() {
		try { return (window.currentBrainPath && window.currentBrainPath()) || 'brain'; } catch { return 'brain'; }
	}

	/* Short form for an OLDER card of the same goal. One goal can appear in several messages (when it was
	   set, when it reported progress). Only the newest is full and has buttons; older ones keep a single
	   state line, so the cards never disagree. */
	function compactHtml(g) {
		return headHtml(g, '', '') + lineOf('rs-muted', (g.understanding || '') + ' · ' + tw('resonance.see_latest'));
	}

	/* A card inside the assistant panel (`rsa-card`) is its own view, not part of the message stream. */
	function isPanelCard(node) { return /(^|\s)rsa-card(\s|$)/.test(String((node && node.className) || '')); }

	/* Draw EVERY card of one goal from the same state: in the stream the last card is full and earlier ones
	   are short; panel cards are always full. A panel card may be hidden (another tab), so it never counts
	   as "the last card": otherwise the visible chat card would fold and the result note would land in the
	   hidden one. */
	function render(target, goal, note) {
		var cards = typeof document !== 'undefined' && document.querySelectorAll
			? Array.prototype.slice.call(document.querySelectorAll('.rs-card[data-goal="' + goal.goal_id + '"]'))
			: [target];
		if (cards.indexOf(target) < 0) cards.push(target);
		var streamCards = cards.filter(function (node) {
			return !isPanelCard(node);
		});
		var newest = streamCards[streamCards.length - 1];
		cards.forEach(function (card) {
			var full = card === newest || isPanelCard(card);
			card._goal = goal;
			card.classList.toggle('rs-done', goal.status !== 'active');
			card.classList.toggle('rs-old', !full);
			card.innerHTML = full ? viewHtml(goal, note, { open: !!card._open }) : compactHtml(goal);
		});
	}

	/* Load one goal for all of its cards. Reopening a chat with many notices of the same goal used to send
	   one GET per card, and each answer redrew every card (50 cards: 50 requests, 2,500 draws). Cards of the
	   same (brain, goal) now share the request in flight and the answer draws each card exactly once. An
	   answer that arrives after a brain switch is dropped. `fresh`: after a click, always read the NEW state
	   instead of joining an older request, so revision and artifact_ref are current. */
	var LOADS_IN_FLIGHT = {};

	function load(card, fresh) {
		var id = card.getAttribute('data-goal');
		var owner = brain();
		var key = owner + '\n' + id;
		var cur = LOADS_IN_FLIGHT[key];
		if (cur && !fresh) {
			if (cur.els.indexOf(card) < 0) cur.els.push(card);
			return cur.promise;
		}
		var job = { els: [card], brain: owner };
		function settle() {
			if (LOADS_IN_FLIGHT[key] === job) delete LOADS_IN_FLIGHT[key];
		}
		function showError(message) {
			job.els.forEach(function (node) {
				node.innerHTML = lineOf('rs-note', message);
			});
		}
		var url = '/goals/' + encodeURIComponent(id) + '?brain=' + encodeURIComponent(owner);
		job.promise = getJson(url, SAME_ORIGIN)
			.then(function (answer) {
				settle();
				if (brain() !== job.brain) return; // brain switched: the answer is for the old one
				if (answer.code === 200 && answer.j.goal) render(job.els[job.els.length - 1], answer.j.goal);
				else showError(answer.j.error || tw('resonance.unavailable'));
			})
			.catch(function () {
				settle();
				showError(tw('resonance.unavailable'));
			});
		if (!fresh) LOADS_IN_FLIGHT[key] = job;
		return job.promise;
	}

	/* Attach a card to a drawn message. Calling again with the same goal on the same message adds nothing. */
	function attachCard(message, marker) {
		if (!message || !marker || !marker.goal_id) return null;
		var existing = message.querySelector && message.querySelector('.rs-card[data-goal="' + marker.goal_id + '"]');
		if (existing) return existing;
		var holder = document.createElement('div');
		holder.className = 'rs-card';
		holder.setAttribute('data-goal', marker.goal_id);
		holder.innerHTML = '<div class="rs-note pg-loading">' + esc(tw('resonance.loading')) + '</div>';
		mount(message, holder);
		load(holder);
		// Design decision: goal notices use only the six shared reactions (reactions.js), and a reaction on
		// a notice wakes the goal to look at the feedback (A2 reason `feedback`). The A3 "useful / not right"
		// row is no longer drawn, so one message never shows two feedback rows. Its API and store stay.
		if (A3_REACT_ROW) drawReactRow(message, marker);
		return holder;
	}

	/* The note after a click, from the server's REAL answer. A4: Allow only says "published" when the
	   server reports `publish` as succeeded or same; a granted scope does not mean the file was written. */
	var DONE_NOTES = {
		fit_no: 'resonance.fit_no_hint',
		out_no: 'resonance.out_no_hint',
		out_ok: 'resonance.out_ok_hint',
		revoke_grant: 'resonance.a4_revoked',
		team_detach: 'resonance.a5_detached',
		reviewer_enable: 'resonance.a5_reviewer_enabled',
	};

	function approvalNoteKey(j) {
		if (!j.submission_id) return 'resonance.a4_approved';
		if (j.publish === 'succeeded' || j.publish === 'same') return 'resonance.a4_approved_draft';
		return j.publish === 'conflict' ? 'resonance.a4_approved_draft_conflict' : 'resonance.a4_approved_draft_pending';
	}

	function noteFor(act, reply) {
		var body = (reply && reply.j) || {};
		if (reply.code === 409) return tw('resonance.changed');
		if (reply.code !== 200) return body.error || tw('resonance.failed');
		if (body.ok === false && body.reason) return body.reason;
		if (act === 'approve_scope') return tw(approvalNoteKey(body));
		return own.call(DONE_NOTES, act) ? tw(DONE_NOTES[act]) : '';
	}

	/* A4: read-only preview of the draft waiting for permission (the exact id and sha on the card). */
	function showDraft(holder, g) {
		var draft = (g.scope || {}).draft || {};
		if (!draft.submission_id) return;
		var open = holder.querySelector('.rs-preview');
		if (open) return open.remove();
		var url = '/goals/' + encodeURIComponent(g.goal_id) + '/drafts/' + encodeURIComponent(draft.submission_id) +
			brainQuery();
		getJson(url, SAME_ORIGIN)
			.then(function (answer) {
				var text = answer.code === 200 ? String(answer.j.content || '') : answer.j.error || tw('resonance.failed');
				holder.insertAdjacentHTML('beforeend', '<pre class="rs-preview">' + esc(text) + '</pre>');
			})
			.catch(function () {
				holder.insertAdjacentHTML('beforeend', lineOf('rs-note', tw('resonance.failed')));
			});
	}

	// Actions that ask once before anything is sent.
	var CONFIRM_KEYS = {
		cancel: 'resonance.cancel_confirm',
		drop: 'resonance.drop_confirm',
		revoke_grant: 'resonance.revoke_confirm',
		team_detach: 'resonance.a5_detach_confirm',
		reviewer_enable: 'resonance.a5_enable_confirm',
	};

	function send(el, act, critId, dir) {
		var g = el._goal;
		if (!g) return;
		if (own.call(CONFIRM_KEYS, act) && !window.confirm(tw(CONFIRM_KEYS[act]))) return;
		if (act === 'draft_preview') return showDraft(el, g);
		var req = requestFor(act, g, critId, dir, newNonce());
		disableAll(el, 'button.rs-act');
		postJson(req.url + brainQuery(), req.body)
			.then(function (res) {
				var note = noteFor(act, res);
				if (res.j.goal) return render(el, res.j.goal, note);
				load(el, true).then(function () {
					if (note) el.insertAdjacentHTML('beforeend', lineOf('rs-note', note));
				});
			})
			.catch(function () {
				render(el, g, tw('resonance.failed'));
			});
	}

	/* One click router for the three kinds of buttons. Expand and collapse only change the view, nothing
	   goes to the server; the choice is kept on the card so a redraw keeps it. */
	var CLICK_ROUTES = [
		{
			button: 'button.rs-act',
			host: '.rs-card',
			run: function (btn, card) {
				var dir = {
					field: btn.getAttribute('data-field'),
					key: btn.getAttribute('data-key'),
					lesson: btn.getAttribute('data-lesson'),
				};
				send(card, btn.getAttribute('data-act'), btn.getAttribute('data-crit'), dir);
			},
		},
		{
			button: 'button.rs-tog',
			host: '.rs-card',
			ready: function (card) {
				return !!card._goal;
			},
			run: function (btn, card) {
				card._open = btn.getAttribute('data-tog') === 'expand';
				card.innerHTML = viewHtml(card._goal, '', { open: card._open });
			},
		},
		{
			button: 'button.rs-react-b',
			host: '.rs-react',
			run: function (btn, row) {
				sendReact(row, btn.getAttribute('data-ract'), btn.getAttribute('data-reason'));
			},
		},
	];

	function routeClick(ev) {
		var from = ev.target;
		if (!from || !from.closest) return;
		CLICK_ROUTES.forEach(function (route) {
			var btn = from.closest(route.button);
			var host = btn && btn.closest(route.host);
			if (!host || (route.ready && !route.ready(host))) return;
			ev.preventDefault();
			route.run(btn, host);
		});
	}

	if (typeof document !== 'undefined' && document.addEventListener) {
		document.addEventListener('click', routeClick);
	}

	// The old per-brain switch is gone (A1): the switch now lives per assistant, in resonance-agent.js.

	var api = {
		tach: splitBlocks,
		viewHtml: viewHtml,
		canChu: needsOwner,
		gonHtml: foldedHtml,
		compactHtml: compactHtml,
		requestFor: requestFor,
		stateKey: stateKey,
		wakeLabel: wakeLabel,
		ve: attachCard,
		render: render,
		A3_REACT_ROW: A3_REACT_ROW,
		reactHtml: reactHtml,
		reactBody: reactBody,
		learnHtml: learnHtml,
		isNotice: isNotice,
		scopeHtml: scopeHtml,
		teamHtml: teamHtml,
		noteFor: noteFor,
		_send: send,
	};
	if (typeof window !== 'undefined') window.NaotaResonance = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
