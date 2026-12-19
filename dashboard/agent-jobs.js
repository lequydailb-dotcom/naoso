/* Jobs tab ("Công việc") of one assistant on the Partners page; it replaced the old Folder tab.
 *
 * Data: GET /agents/{slug}/jobs. The server gathers every job carrying this assistant's agent_key,
 * whatever it came from (a team, its private chat, Auto, a workflow, a reminder or loop), straight
 * from the original records. Filtering by source and by status (Doing, Waiting, Needs you, Done)
 * and paging happen on the server; "See more" asks for the next page.
 *
 * A card shows the source, the assistant's role, when it last changed, the next step (worked out
 * by the server), the result or the reason, and for a verify job what it checks. Buttons call the
 * routes the source itself owns: Open, Cancel, Resume (a paused goal, sent with its revision),
 * Priority (a job queued in a team), Verify this (opens the form with the job linked).
 *
 * Two cards have their own layout. "Needs you" names the decision first, shows who asks what and
 * puts the buttons that settle it on the card. "Waiting" stays calm and says what it waits for.
 *
 * Assigning: request, done criteria, where the answer goes (private chat or one of the
 * assistant's teams), plain job or verification, then a confirm step. The `nonce` survives resends
 * so a retry after a network drop returns the job already created instead of a second one.
 *
 * Live updates: while mounted, team packets, goal changes, background results and changes made in
 * this tab all trigger one reload, coalesced over a short delay. Kanban has no socket of its own,
 * so a slow poll runs while the page is visible. `destroy` removes every listener.
 *
 * Self-started Auto runs arrive as codes (`title_code`, `outcome`) and are put into words here.
 * Reminders and loops running as the assistant have their own source; their Open button leads to
 * the Tasks page. The Done section folds like the archive and remembers its last state
 * (`naota.ajobs.done_open`), so the tab opens on what is still going.
 *
 * Every *Html function is pure (tested under node); `mount` wires events and calls the API.
 */
(function () {
	'use strict';

	var strings = {};

	// Translate `key`; `{name}` placeholders take values from `vars`, unknown ones stay as written.
	function say(key, vars) {
		var translate = typeof window !== 'undefined' && window.t;
		var text = translate ? window.t(key, vars) : strings[key] || key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, function (whole, field) {
			return Object.prototype.hasOwnProperty.call(vars, field) ? String(vars[field]) : whole;
		});
	}

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	function icon(name) {
		return typeof window !== 'undefined' && window.ic ? window.ic(name) : '';
	}

	// Small markup builders: `<tag class="cls">inner</tag>` and a plain type="button".
	function wrap(tag, cls, inner) {
		return '<' + tag + ' class="' + cls + '">' + inner + '</' + tag + '>';
	}
	function button(cls, attrs, inner) {
		return '<button type="button" class="' + cls + '"' + attrs + '>' + inner + '</button>';
	}
	function dataAttr(name, value) {
		return ' ' + name + '="' + value + '"';
	}

	var PAGE_SIZE = 30;
	var RELOAD_DELAY_MS = 800;
	var POLL_EVERY_MS = 20000;
	var BUCKET_ORDER = ['needs_you', 'running', 'waiting', 'done'];
	var SOURCE_ORDER = ['team', 'chat', 'auto', 'workflow', 'schedule'];
	var BUCKET_LABEL = {
		needs_you: 'ajobs.b.needs_you',
		running: 'ajobs.b.running',
		waiting: 'ajobs.b.waiting',
		done: 'ajobs.b.done',
	};
	// Four roles are shown. Older role codes still map to a label so stored jobs never show a raw code.
	var ROLE_LABEL = {
		coordinator: 'ajobs.role.coordinator',
		worker: 'ajobs.role.worker',
		helper: 'ajobs.role.helper',
		verifier: 'ajobs.role.verifier',
		verifier_legacy: 'ajobs.role.verifier_legacy',
		assignee: 'ajobs.role.worker',
		owner: 'ajobs.role.worker',
		reviewer: 'ajobs.role.verifier_legacy',
	};
	var SOURCE_LABEL = {
		team: 'ajobs.src.team',
		chat: 'ajobs.src.chat',
		auto: 'ajobs.src.auto',
		workflow: 'ajobs.src.workflow',
		schedule: 'ajobs.src.schedule',
	};
	var SOURCE_FILTER_LABEL = {
		team: 'ajobs.srcf.team',
		chat: 'ajobs.srcf.chat',
		auto: 'ajobs.srcf.auto',
		workflow: 'ajobs.srcf.workflow',
		schedule: 'ajobs.srcf.schedule',
	};
	var REASON_LABEL = {
		review_removed: 'ajobs.reason.review_removed',
		paused: 'ajobs.reason.paused',
		stuck_closed: 'ajobs.reason.stuck_closed',
	};
	var SOURCE_ICON = {
		team: 'users',
		chat: 'message-circle',
		auto: 'zap',
		workflow: 'workflow',
		schedule: 'repeat',
	};
	var DONE_OPEN_STORAGE = 'naota.ajobs.done_open';

	// ---------------------------------------------------------------------------------------
	// Words
	// ---------------------------------------------------------------------------------------

	// A team whose name already starts with the word "Team" must not read "Team Team QA".
	function teamWord() {
		return say('ajobs.src.team', { name: '' }).trim().toLowerCase();
	}
	function namedWithTeamWord(name, word) {
		return !!word && name.toLowerCase().indexOf(word + ' ') === 0;
	}
	// "Team {name}" label.
	function teamLabel(raw) {
		var name = String(raw || '');
		if (namedWithTeamWord(name, teamWord())) return name;
		return say('ajobs.src.team', { name: name });
	}
	// The name without its leading "Team", for sentences that already say "team {team}".
	function bareTeam(raw) {
		var name = String(raw || '');
		var word = teamWord();
		return namedWithTeamWord(name, word) ? name.slice(word.length + 1) : name;
	}

	function sourceText(job) {
		if (job.source !== 'team') return say(SOURCE_LABEL[job.source] || 'ajobs.src.chat');
		var name = String(job.source_label || '');
		var word = teamWord();
		if (word && name.toLowerCase().indexOf(word) === 0) return name;
		return say('ajobs.src.team', { name: name });
	}

	function secondsSince(ts, nowSec) {
		var now = nowSec != null ? nowSec : Date.now() / 1000;
		return Math.max(0, Math.floor(now - Number(ts)));
	}

	// "5 minutes ago", reusing the notification bell's relative time keys.
	function relTime(ts, nowSec) {
		if (!ts) return '';
		var age = secondsSince(ts, nowSec);
		if (age >= 86400) return say('noti.ago_day', { count: Math.floor(age / 86400) });
		if (age >= 3600) return say('noti.ago_hour', { count: Math.floor(age / 3600) });
		if (age >= 60) return say('noti.ago_min', { count: Math.floor(age / 60) });
		return say('noti.ago_now');
	}

	// How long a card has waited ("5 min", "10 h", "3 days"); nothing under a minute.
	function waitText(ts, nowSec) {
		if (!ts) return '';
		var age = secondsSince(ts, nowSec);
		if (age >= 86400) return say('ajobs.dur.day', { n: Math.floor(age / 86400) });
		if (age >= 3600) return say('ajobs.dur.hour', { n: Math.floor(age / 3600) });
		if (age >= 60) return say('ajobs.dur.min', { n: Math.floor(age / 60) });
		return '';
	}

	// Auto goals send a reason CODE (engine_blocked, budget, guard...). The goal card's state table
	// (chat-resonance.js) puts it into words; an unknown code gets one generic sentence so no raw
	// code reaches the owner. A reason that is already a sentence (team or chat jobs) is kept.
	var GENERIC_GOAL_STATES = [
		'resonance.st_working',
		'resonance.st_blocked',
		'resonance.st_running',
	];
	function reasonText(raw) {
		var reason = String(raw || '');
		if (!/^[a-z][a-z0-9_]*$/.test(reason)) return reason;
		var goals = typeof window !== 'undefined' ? window.NaotaResonance : null;
		var stateKey = '';
		if (goals && goals.stateKey)
			stateKey = goals.stateKey({ status: 'active', block_reason: reason });
		if (stateKey && GENERIC_GOAL_STATES.indexOf(stateKey) < 0) return say(stateKey);
		return say('ajobs.reason.code_generic');
	}

	// The next step as the server coded it (code plus fields), read out in words.
	var NEXT_STEP = {
		queue: function (step) {
			return step.n ? say('ajobs.next.queue', { n: step.n, team: bareTeam(step.team) }) : '';
		},
		busy: function (step) {
			return say('ajobs.next.busy', { team: bareTeam(step.team) });
		},
		// Stuck on the background engine: say how to fix it; the card holds the buttons.
		engine: function () {
			return say('ajobs.next.engine');
		},
		needs_you: function (step) {
			if (!step.reason) return say('ajobs.next.needs_you_plain');
			return say('ajobs.next.needs_you', { reason: reasonText(step.reason) });
		},
		board_off: function () {
			return say('ajobs.next.board_off');
		},
		agent_busy: function () {
			return say('ajobs.next.agent_busy');
		},
		queued: function () {
			return say('ajobs.next.queued');
		},
		resume: function () {
			return say('ajobs.next.resume');
		},
		// A workflow run the assistant is part of: which step runs now and whose it is.
		wf_mine: function (step) {
			return say('ajobs.next.wf_mine', { n: step.n });
		},
		wf_other: function (step) {
			if (!step.agent) return say('ajobs.next.wf_other_plain', { n: step.n });
			return say('ajobs.next.wf_other', { n: step.n, agent: step.agent });
		},
		wf_review: function () {
			return say('ajobs.next.wf_review');
		},
		wf_stale: function () {
			return say('ajobs.next.wf_stale');
		},
		// A reminder or loop running as the assistant: when it runs next, or why it will not.
		sched_next: function (step) {
			return step.at ? say('ajobs.next.sched_next', { when: whenText(step.at, step.now) }) : '';
		},
		sched_paused: function () {
			return say('ajobs.next.sched_paused');
		},
		loop_off: function () {
			return say('ajobs.next.loop_off');
		},
		loop_paused: function () {
			return say('ajobs.next.loop_paused');
		},
	};
	function nextText(job) {
		var step = job && job.next;
		if (!step || !step.code) return '';
		if (!Object.prototype.hasOwnProperty.call(NEXT_STEP, step.code)) return '';
		return NEXT_STEP[step.code](step);
	}

	function twoDigits(n) {
		return (n < 10 ? '0' : '') + n;
	}

	// An upcoming time, short: "15:00" today, "15:00 tomorrow", "15:00 03/12" further out.
	function whenText(ts, nowSec) {
		var at = new Date(Number(ts) * 1000);
		var now = new Date((nowSec != null ? nowSec : Date.now() / 1000) * 1000);
		if (isNaN(at.getTime())) return '';
		var clock = twoDigits(at.getHours()) + ':' + twoDigits(at.getMinutes());
		function midnight(d) {
			return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
		}
		var daysAhead = Math.round((midnight(at) - midnight(now)) / 86400000);
		if (daysAhead <= 0) return clock;
		if (daysAhead === 1) return say('ajobs.when_tomorrow', { time: clock });
		return clock + ' ' + twoDigits(at.getDate()) + '/' + twoDigits(at.getMonth() + 1);
	}

	function repeatText(job) {
		var rule = job && job.repeat;
		if (!rule) return '';
		if (rule.text) return rule.text;
		var minutes = rule.every_min;
		if (!minutes) return '';
		if (minutes >= 60 && minutes % 60 === 0) return say('ajobs.repeat_hours', { n: minutes / 60 });
		return say('ajobs.repeat_min', { n: minutes });
	}

	// Runs the assistant started on its own come as codes; these tables word them.
	var RUN_TITLE = {
		scan: 'ajobs.run.scan',
		review: 'ajobs.run.review',
		reaction_review: 'ajobs.run.reaction_review',
		judge: 'ajobs.run.judge',
	};
	var RUN_OUTCOME = {
		none: 'ajobs.run.out.none',
		did: 'ajobs.run.out.did',
		said: 'ajobs.run.out.said',
		held: 'ajobs.run.out.held',
		proposed: 'ajobs.run.out.proposed',
		enqueued: 'ajobs.run.out.enqueued',
	};
	function titleText(job) {
		if (!job || !job.title_code) return String((job && job.title) || '');
		return say(RUN_TITLE[job.title_code] || RUN_TITLE.scan);
	}
	function outcomeText(job) {
		var outcome = job && job.outcome;
		if (!outcome || !outcome.code) return '';
		if (outcome.code === 'reviewed') {
			if (!outcome.n) return say('ajobs.run.out.reviewed_none');
			return say('ajobs.run.out.reviewed', { n: outcome.n });
		}
		var key = RUN_OUTCOME[outcome.code];
		return key ? say(key) : '';
	}
	// How a job ended: for a self-run its ending, then the work itself ("Did it itself: sent the quote").
	function resultText(job) {
		var ending = outcomeText(job);
		var work = String((job && job.result) || '');
		if (ending && work) return ending + ': ' + work;
		return ending || work;
	}

	// ---------------------------------------------------------------------------------------
	// The "Needs you" card
	// ---------------------------------------------------------------------------------------
	// The first line names the decision, the body says who asks what (the assistant's question,
	// the checker's points), "Done so far" shows the work, and the buttons that settle it are on
	// the card itself. Open and Cancel go to a quiet footer, Cancel last.
	var ASK_LABEL = {
		question: 'ajobs.ask.k.question',
		check: 'ajobs.ask.k.check',
		review: 'ajobs.ask.k.review',
		permission: 'ajobs.ask.k.permission',
		stuck: 'ajobs.ask.k.stuck',
		engine: 'ajobs.ask.k.engine',
		other: 'ajobs.ask.k.other',
	};
	var ASK_ICON = {
		question: 'circle-help',
		check: 'list-checks',
		review: 'eye',
		permission: 'key-round',
		stuck: 'circle-alert',
		engine: 'cpu',
		other: 'hand',
	};
	// The text box on the card and what its content is sent as. A question always has it open.
	var BOX_SEND = {
		answer: 'ajobs.ask.send_answer',
		fix: 'ajobs.ask.fix_send',
		change: 'ajobs.ask.change_send',
	};
	var BOX_PLACEHOLDER = {
		answer: 'ajobs.ask.answer_ph',
		fix: 'ajobs.ask.fix_ph',
		change: 'ajobs.ask.change_ph',
	};

	function askKind(job) {
		if (job && job.ask && ASK_LABEL[job.ask.kind]) return job.ask.kind;
		var code = job && job.next && job.next.code;
		if (code === 'engine') return 'engine';
		return code === 'wf_review' ? 'review' : 'other';
	}

	// Inside a sentence a file path reads as its file name ("trading/log.md" -> "log.md"); links stay whole.
	var PATH_WORD = /^([`"'(]*)(?:[\w.\-]+\/)+([\w.\-]+\.[A-Za-z0-9]{1,6})([`"'),.;:!?]*)$/;
	function shortPaths(text) {
		var pieces = String(text == null ? '' : text).split(/(\s+)/);
		for (var i = 0; i < pieces.length; i++) {
			if (pieces[i].indexOf('://') < 0) pieces[i] = pieces[i].replace(PATH_WORD, '$1$2$3');
		}
		return pieces.join('');
	}

	// On the assistant's own tab its name in a title is noise: "Mia review the order" -> "Review the
	// order", "Write a post · Mia" -> "Write a post".
	function cleanTitle(title, name) {
		var text = String(title || '');
		var who = String(name || '').trim();
		if (!who) return text;
		if (text.toLowerCase().indexOf(who.toLowerCase() + ' ') === 0 && text.length > who.length + 1) {
			text = text.slice(who.length + 1).replace(/^[\s:,\-]+/, '');
			text = text.charAt(0).toUpperCase() + text.slice(1);
		}
		var suffix = ' · ' + who;
		var endsWithName = text.slice(-suffix.length).toLowerCase() === suffix.toLowerCase();
		if (text.length > suffix.length && endsWithName) text = text.slice(0, -suffix.length);
		return text;
	}

	// Which text box the card shows: "answer" for a question, otherwise only the one the owner opened.
	function boxOf(job, ui) {
		var kind = askKind(job);
		if (kind === 'question') return 'answer';
		var opened = ui.askBox && ui.askBox[job.id];
		if (kind === 'check' && opened === 'fix') return opened;
		if (kind === 'review' && opened === 'change') return opened;
		return '';
	}
	function boxId(job) {
		return 'ajAsk-' + String(job.id).replace(/[^A-Za-z0-9_-]/g, '_');
	}

	function askBodyHtml(job, ui, kind, parts) {
		var ask = job.ask || {};
		var name = ui.name || '';
		if (kind === 'question') {
			var asker = name ? say('ajobs.ask.asks', { name: name }) : say('ajobs.ask.asks_plain');
			var question = shortPaths(ask.text || reasonText(job.reason));
			return wrap(
				'div',
				'aj-ask-body',
				wrap('div', 'aj-ask-who', escapeHtml(asker)) +
					wrap('div', 'aj-ask-q', escapeHtml(question)),
			);
		}
		if (kind === 'check') {
			var points = (ask.points || [])
				.map(function (point) {
					return '<li>' + escapeHtml(shortPaths(point)) + '</li>';
				})
				.join('');
			var list = points
				? wrap('ul', 'aj-ask-pts', points)
				: wrap('div', 'aj-ask-q', escapeHtml(say('ajobs.ask.check_none')));
			var hint = ask.retried
				? wrap('div', 'aj-ask-hint', escapeHtml(say('ajobs.ask.check_retried')))
				: '';
			return wrap(
				'div',
				'aj-ask-body',
				wrap('div', 'aj-ask-who', escapeHtml(say('ajobs.ask.check_head'))) + list + hint,
			);
		}
		var text;
		if (kind === 'review')
			text = job.ask ? say('ajobs.ask.review_body') : say('ajobs.next.wf_review');
		else if (kind === 'permission') text = say('ajobs.ask.permission_body');
		else if (kind === 'stuck') text = ask.text || say('ajobs.ask.stuck_body');
		else if (kind === 'engine') text = say('ajobs.next.engine');
		else {
			var nextWords = job.next && job.next.code !== 'needs_you' ? nextText(job) : '';
			var blockReason = reasonText((job.next && job.next.reason) || job.reason);
			text = parts.why || nextWords || blockReason || say('ajobs.next.needs_you_plain');
		}
		return wrap('div', 'aj-ask-body', wrap('div', 'aj-ask-q', escapeHtml(shortPaths(text))));
	}

	function cardFooter(job, parts, info, more) {
		var line = info.length ? wrap('span', 'aj-ask-line', escapeHtml(info.join(' · '))) : '';
		var extra = more ? wrap('span', 'aj-ask-more', more) : '';
		var source = wrap(
			'span',
			'aj-src',
			icon(SOURCE_ICON[job.source] || 'circle') + escapeHtml(sourceText(job)),
		);
		return wrap('div', 'aj-ask-foot', source + (parts.roles || '') + line + extra);
	}

	function cardTitle(title, ui) {
		return (
			'<div class="aj-title" title="' +
			escapeHtml(title) +
			'">' +
			escapeHtml(cleanTitle(title, ui.name)) +
			'</div>'
		);
	}

	function askHtml(job, ui, parts) {
		ui = ui || {};
		var kind = askKind(job);
		var ask = job.ask || {};
		var safeId = escapeHtml(job.id);
		var disabled = ui.busy && ui.busy[job.id] ? ' disabled' : '';
		function decision(cls, attr, iconName, key) {
			return button(
				'ws-btn ' + cls,
				dataAttr(attr, safeId) + disabled,
				(iconName ? icon(iconName) : '') + escapeHtml(say(key)),
			);
		}
		var box = boxOf(job, ui);
		var actions = '';
		var besideOpen = '';
		// The buttons that settle it, main one first. A question is answered in its box; a job from
		// Auto, a team or a workflow keeps what its source offers (change engine, resume, priority).
		if (!job.ask) {
			// Only a button that clears the block is the main one; Priority never is. With none (a
			// blocked team job) Open is the way forward and stays in the row, Priority beside it.
			var clears = parts.fix + parts.resume;
			if (clears) actions = clears.replace('class="ws-btn ', 'class="ws-btn primary ') + parts.prio;
			else besideOpen = parts.prio;
		} else if (kind === 'check' && box !== 'fix') {
			actions =
				decision('primary aj-ask-fix', 'data-aj-ask-box', 'rotate-cw', 'ajobs.ask.fix') +
				decision('aj-ask-accept', 'data-aj-ask-accept', 'check', 'ajobs.ask.accept');
		} else if (kind === 'review' && box !== 'change') {
			actions =
				decision('primary aj-ask-approve', 'data-aj-ask-approve', 'check', 'ajobs.ask.approve') +
				decision('aj-ask-change', 'data-aj-ask-box', '', 'ajobs.ask.change');
		} else if (kind === 'permission') {
			actions = decision(
				'primary aj-ask-grant',
				'data-aj-ask-grant',
				'key-round',
				'ajobs.ask.grant',
			);
		} else if (kind === 'stuck') {
			actions = decision('primary aj-ask-retry', 'data-aj-ask-retry', 'rotate-cw', 'ajobs.retry');
		}
		var boxHtml = box ? askBoxHtml(job, ui, box, safeId, decision) : '';
		var problem = ui.askErr && ui.askErr[job.id];
		var errorHtml = problem
			? '<div class="aj-err" role="alert">' + escapeHtml(problem) + '</div>'
			: '';
		// A workflow run waiting for review has no ask: its last step's output is what gets approved.
		var doneSoFar =
			ask.did || (!job.ask && kind === 'review' ? String(job.result || '').slice(0, 400) : '');
		var didHtml = '';
		if (doneSoFar) {
			didHtml = wrap(
				'div',
				'aj-ask-did',
				wrap('span', 'aj-ask-did-l', escapeHtml(say('ajobs.ask.did'))) +
					' ' +
					escapeHtml(shortPaths(doneSoFar)),
			);
		}
		var waited = waitText(job.updated_at, ui.now);
		// Without a decision button of its own, Open is the way forward and stays in the action row.
		var hasOwnDecision = !!(actions || box);
		var footOpen = hasOwnDecision ? parts.open : '';
		var row = actions || (hasOwnDecision ? '' : parts.open + besideOpen);
		var top =
			wrap('span', 'aj-ask-kind', icon(ASK_ICON[kind]) + escapeHtml(say(ASK_LABEL[kind]))) +
			(waited
				? wrap('span', 'aj-ask-wait', escapeHtml(say('ajobs.ask.waited', { when: waited })))
				: '');
		return (
			'<li class="aj-job aj-needs_you aj-ask aj-ask-' +
			kind +
			'" data-aj-id="' +
			safeId +
			'">' +
			wrap('div', 'aj-ask-top', top) +
			cardTitle(parts.title, ui) +
			askBodyHtml(job, ui, kind, parts) +
			didHtml +
			parts.link +
			boxHtml +
			errorHtml +
			(row ? wrap('div', 'aj-acts aj-ask-acts', row) : '') +
			cardFooter(job, parts, parts.lines, footOpen + parts.verify + parts.cancel) +
			'</li>'
		);
	}

	function askBoxHtml(job, ui, box, safeId, decision) {
		var fieldId = boxId(job);
		var draft = (ui.askDraft && ui.askDraft[job.id]) || '';
		var placeholder = escapeHtml(say(BOX_PLACEHOLDER[box]));
		var closer =
			box === 'answer'
				? ''
				: button(
						'ws-btn aj-ask-close',
						dataAttr('data-aj-ask-close', safeId),
						escapeHtml(say('ajobs.ask.close')),
					);
		return wrap(
			'div',
			'aj-ask-box',
			'<label class="aj-sr" for="' +
				fieldId +
				'">' +
				placeholder +
				'</label>' +
				'<textarea id="' +
				fieldId +
				'" class="aj-ask-ta" data-aj-ask-ta="' +
				safeId +
				'" rows="2" maxlength="2000" placeholder="' +
				placeholder +
				'">' +
				escapeHtml(draft) +
				'</textarea>' +
				wrap(
					'div',
					'aj-acts',
					decision('primary aj-ask-send', 'data-aj-ask-send', 'send', BOX_SEND[box]) + closer,
				),
		);
	}

	// ---------------------------------------------------------------------------------------
	// The "Waiting" card
	// ---------------------------------------------------------------------------------------
	// Nothing is asked of the owner, so it stays quiet (grey edge, no badge): the title, one plain
	// line on what it waits for (the job it waits behind, by name), and a footer with when it
	// joined the queue, Open and Cancel. The one wait the owner must clear, AI self-running being
	// off, turns amber and offers to switch it on or to run this job alone.
	function waitWhy(job) {
		var step = (job && job.next) || {};
		if (step.code === 'agent_busy') {
			var text = step.title
				? say('ajobs.wait.after', { title: step.title })
				: say('ajobs.next.agent_busy');
			return { icon: 'hourglass', text: text };
		}
		if (step.code === 'queued') return { icon: 'clock', text: say('ajobs.wait.queued') };
		var words = nextText(job);
		if (!words) return null;
		return { icon: step.code === 'queue' ? 'list-ordered' : 'clock', text: words };
	}

	function waitHtml(job, ui, parts) {
		ui = ui || {};
		var safeId = escapeHtml(job.id);
		var boardOff = !!(job.board_off || (job.next && job.next.code === 'board_off'));
		var disabled = ui.busy && (ui.busy[job.id] || ui.busy.orch) ? ' disabled' : '';
		var body = '';
		if (boardOff) {
			body = wrap(
				'div',
				'aj-wait-off',
				icon('power') + '<span>' + escapeHtml(say('ajobs.board_off')) + '</span>',
			);
		} else {
			var why = waitWhy(job);
			if (why)
				body = wrap(
					'div',
					'aj-wait-why',
					icon(why.icon) + '<span>' + escapeHtml(why.text) + '</span>',
				);
		}
		var actions = '';
		if (boardOff) {
			actions += button(
				'ws-btn primary aj-orch-on',
				dataAttr('data-aj-orch-on', safeId) + disabled,
				icon('power') + escapeHtml(say('ajobs.wait.turn_on')),
			);
			if (job.start) {
				actions += button(
					'ws-btn aj-start',
					dataAttr('data-aj-start', safeId) + disabled,
					icon('play') + escapeHtml(say('ajobs.wait.run_one')),
				);
			}
		}
		// A paused Auto goal keeps Resume (as the main button) and Change engine; a team queue keeps Priority.
		var sourceButtons = parts.fix + parts.resume + parts.prio;
		if (sourceButtons && !actions)
			sourceButtons = sourceButtons.replace('class="ws-btn ', 'class="ws-btn primary ');
		actions += sourceButtons;
		// A Kanban or team job sits in a queue ("queued 5 min ago"); anything else says when it last changed.
		var inQueue = job.source === 'chat' || job.source === 'team';
		var ago = relTime(job.updated_at, ui.now);
		var since = '';
		if (ago && !inQueue) since = say('ajobs.updated', { when: ago });
		else if (ago)
			since =
				ago === say('noti.ago_now')
					? say('ajobs.wait.since_now')
					: say('ajobs.wait.since', { when: ago });
		var info = since ? parts.lines.concat([since]) : parts.lines.concat([]);
		var more =
			parts.open || parts.verify || parts.cancel ? parts.open + parts.verify + parts.cancel : '';
		return (
			'<li class="aj-job aj-waiting aj-wait' +
			(boardOff ? ' aj-wait-stuck' : '') +
			'" data-aj-id="' +
			safeId +
			'">' +
			cardTitle(parts.title, ui) +
			body +
			parts.link +
			(actions ? wrap('div', 'aj-acts aj-ask-acts', actions) : '') +
			cardFooter(job, parts, info, more) +
			'</li>'
		);
	}

	// ---------------------------------------------------------------------------------------
	// Any other card
	// ---------------------------------------------------------------------------------------

	function infoLines(job) {
		var lines = [];
		if (job.progress && job.progress.total) {
			lines.push(say('ajobs.progress', { done: job.progress.done, total: job.progress.total }));
		}
		if (job.queue_pos && !job.next) lines.push(say('ajobs.queue_pos', { n: job.queue_pos }));
		if (job.board_off && !(job.next && job.next.code === 'board_off'))
			lines.push(say('ajobs.board_off'));
		if (job.cancelled) lines.push(say('ajobs.cancelled'));
		if (job.failed) lines.push(say('ajobs.failed'));
		if (job.auto_close_days) lines.push(say('ajobs.auto_close', { n: job.auto_close_days }));
		var repeat = repeatText(job);
		if (repeat) lines.push(repeat);
		if (job.source === 'schedule' && job.bucket === 'running')
			lines.push(say('ajobs.sched_running'));
		return lines;
	}

	// The reason line. Auto goal reason codes (paused, fixed reviewer removed) are put into words;
	// other reasons show as written. A next step "Needs you: <reason>" already carries it, and a
	// broken self-run says so plainly without its raw cause (an error class name).
	function whyLine(job) {
		if (job.source === 'schedule')
			return job.last_error ? say('ajobs.sched_err', { why: job.last_error }) : '';
		if (job.kind === 'auto_run') return job.failed ? say('ajobs.run.failed') : '';
		if (REASON_LABEL[job.reason_code]) return say(REASON_LABEL[job.reason_code]);
		var step = job.next;
		if (step && (step.code === 'engine' || (step.code === 'needs_you' && step.reason))) return '';
		return reasonText(job.reason);
	}

	function linkHtml(job) {
		if (!job.link) return '';
		var linked = job.link.title || (job.link.missing ? say('ajobs.link_missing') : job.link.id);
		var opener = job.link.open
			? button(
					'ws-btn aj-link-open',
					dataAttr('data-aj-link', escapeHtml(job.id)),
					escapeHtml(say('ajobs.open')),
				)
			: '';
		return wrap(
			'div',
			'aj-link',
			icon('circle-check') +
				'<span>' +
				escapeHtml(say('ajobs.link_label', { title: linked })) +
				'</span>' +
				opener,
		);
	}

	function canOpen(job) {
		var target = job.open;
		if (!target) return target;
		return (
			target.team_id ||
			target.session_id ||
			target.task_id ||
			(target.kind === 'workflow' && target.slug) ||
			target.kind === 'tasks'
		);
	}

	// Every button a card can carry, as markup; '' when the job does not offer it.
	function cardButtons(job, ui) {
		var safeId = escapeHtml(job.id);
		var working = ui.busy && ui.busy[job.id];
		var cancelling = ui.cancelling && ui.cancelling[job.id];
		var off = function (flag) {
			return flag ? ' disabled' : '';
		};
		var found = { fix: '', resume: '', open: '', prio: '', cancel: '', verify: '' };
		if (job.fix === 'models') {
			found.fix = button(
				'ws-btn aj-fix',
				dataAttr('data-aj-fix', 'models'),
				icon('cpu') + escapeHtml(say('ajobs.fix_models')),
			);
		}
		if (job.resume) {
			var again = job.resume.label === 'retry';
			found.resume = button(
				'ws-btn aj-resume',
				dataAttr('data-aj-resume', safeId) + off(working),
				escapeHtml(say(again ? 'ajobs.retry' : 'ajobs.resume')),
			);
		}
		if (canOpen(job)) {
			found.open = button(
				'ws-btn aj-open',
				dataAttr('data-aj-open', safeId),
				icon('external-link') + escapeHtml(say('ajobs.open')),
			);
		}
		if (job.priority) {
			found.prio = button(
				'ws-btn aj-prio',
				dataAttr('data-aj-prio', safeId) + off(working),
				escapeHtml(say(job.priority.on ? 'ajobs.prio_on' : 'ajobs.prio_off')),
			);
		}
		if (job.cancel) {
			found.cancel = button(
				'ws-btn aj-cancel',
				dataAttr('data-aj-cancel', safeId) + off(cancelling),
				escapeHtml(say(cancelling ? 'ajobs.cancelling' : 'ajobs.cancel')),
			);
		}
		// NAOTA keeps "Verify this" on every job, the Needs you and Waiting cards included (in their
		// footer). A workflow run or a self-run cannot be verified: resolve_link knows only goals,
		// team jobs and Kanban jobs.
		var verifiable =
			job.kind !== 'verify' &&
			job.kind !== 'auto_run' &&
			job.source !== 'workflow' &&
			job.source !== 'schedule';
		if (ui.canVerify && verifiable) {
			found.verify = button(
				'ws-btn aj-verify',
				dataAttr('data-aj-verify', safeId),
				escapeHtml(say('ajobs.verify_this')),
			);
		}
		return found;
	}

	function jobHtml(job, ui) {
		ui = ui || {};
		var seenRoles = [];
		(job.roles || []).forEach(function (role) {
			if (seenRoles.indexOf(role) < 0) seenRoles.push(role);
		});
		var roles = seenRoles
			.map(function (role) {
				return wrap(
					'span',
					'aj-role aj-role-' + escapeHtml(role),
					escapeHtml(say(ROLE_LABEL[role] || 'ajobs.role.worker')),
				);
			})
			.join('');
		var lines = infoLines(job);
		// The two special cards say how long they waited instead of "Updated ...".
		var specialLines = lines.slice();
		var changedAgo = relTime(job.updated_at, ui.now);
		if (changedAgo) {
			lines.push(
				say(job.source === 'schedule' ? 'ajobs.sched_last' : 'ajobs.updated', { when: changedAgo }),
			);
		}
		var why = whyLine(job);
		var title = titleText(job);
		var link = linkHtml(job);
		var btn = cardButtons(job, ui);
		// "Doing" says nothing on the assistant's own tab; a team role (lead, helper) still does.
		var meaningfulRoles = (job.roles || []).some(function (role) {
			return role !== 'worker' && role !== 'assignee' && role !== 'owner';
		});
		var parts = {
			title: title,
			lines: specialLines,
			link: link,
			roles: meaningfulRoles ? roles : '',
			fix: btn.fix,
			resume: btn.resume,
			open: btn.open,
			prio: btn.prio,
			verify: btn.verify,
			cancel: btn.cancel,
		};
		if (job.bucket === 'waiting' && job.source !== 'schedule' && job.source !== 'workflow') {
			var boardOffLine = say('ajobs.board_off');
			parts.lines = specialLines.filter(function (line) {
				return line !== boardOffLine;
			});
			return waitHtml(job, ui, parts);
		}
		if (job.bucket === 'needs_you') {
			parts.why = why;
			return askHtml(job, ui, parts);
		}
		var safeId = escapeHtml(job.id);
		var bucket = escapeHtml(job.bucket);
		// A finished job stays until the owner looks at it and presses Done, which archives it.
		var doneButton = '';
		if (job.bucket === 'done' && !job.archived_at) {
			doneButton = button(
				'ws-btn aj-done-btn',
				dataAttr('data-aj-archive', safeId),
				icon('check') + escapeHtml(say('ajobs.mark_done')),
			);
		}
		var actions = btn.fix + btn.resume + btn.open + btn.prio + btn.verify + btn.cancel + doneButton;
		var next = nextText(job);
		var result = resultText(job);
		var head =
			'<span class="aj-title" title="' +
			escapeHtml(title) +
			'">' +
			escapeHtml(title) +
			'</span>' +
			wrap(
				'span',
				'aj-state aj-state-' + bucket,
				escapeHtml(say(BUCKET_LABEL[job.bucket] || 'ajobs.b.waiting')),
			);
		var meta =
			wrap(
				'span',
				'aj-src',
				icon(SOURCE_ICON[job.source] || 'circle') + escapeHtml(sourceText(job)),
			) + roles;
		return (
			'<li class="aj-job aj-' +
			bucket +
			'" data-aj-id="' +
			safeId +
			'">' +
			wrap('div', 'aj-top', head) +
			wrap('div', 'aj-meta', meta) +
			(next ? wrap('div', 'aj-next', escapeHtml(next)) : '') +
			(lines.length ? wrap('div', 'aj-line', escapeHtml(lines.join(' · '))) : '') +
			link +
			(why ? wrap('div', 'aj-reason', escapeHtml(why)) : '') +
			(result ? wrap('div', 'aj-result', escapeHtml(result)) : '') +
			(actions ? wrap('div', 'aj-acts', actions) : '') +
			'</li>'
		);
	}

	function foldToggle(cls, open, label, count) {
		return (
			'<button type="button" class="' +
			cls +
			'" aria-expanded="' +
			(open ? 'true' : 'false') +
			'">' +
			icon(open ? 'chevron-down' : 'chevron-right') +
			label +
			' <span class="aj-n">' +
			count +
			'</span></button>'
		);
	}

	// Jobs the owner pressed Done on, folded at the bottom. Only here can jobs be deleted (one or all).
	function archiveHtml(list, ui) {
		if (!list.length) return '';
		var open = !!ui.archOpen;
		var clear = open
			? button('ws-btn aj-arch-clear', '', icon('trash-2') + escapeHtml(say('ajobs.archive_clear')))
			: '';
		var head = wrap(
			'div',
			'aj-arch-head',
			foldToggle('aj-arch-toggle', open, escapeHtml(say('ajobs.archive')), list.length) + clear,
		);
		if (!open) return wrap('section', 'aj-sec aj-arch', head);
		var items = list
			.map(function (job) {
				var safeId = escapeHtml(job.id);
				var title = escapeHtml(titleText(job));
				var result = resultText(job);
				var buttons =
					button(
						'ws-btn',
						dataAttr('data-aj-unarchive', safeId),
						escapeHtml(say('ajobs.archive_back')),
					) +
					button(
						'ws-btn aj-cancel',
						dataAttr('data-aj-delete', safeId),
						icon('trash-2') + escapeHtml(say('ajobs.archive_delete')),
					);
				return (
					'<li class="aj-job aj-archived" data-aj-id="' +
					safeId +
					'">' +
					wrap(
						'div',
						'aj-top',
						'<span class="aj-title" title="' + title + '">' + title + '</span>',
					) +
					(result ? wrap('div', 'aj-result', escapeHtml(result)) : '') +
					wrap('div', 'aj-acts', buttons) +
					'</li>'
				);
			})
			.join('');
		return wrap('section', 'aj-sec aj-arch', head + wrap('ul', 'aj-list', items));
	}

	function jobList(jobs, ui) {
		return wrap(
			'ul',
			'aj-list',
			jobs
				.map(function (job) {
					return jobHtml(job, ui);
				})
				.join(''),
		);
	}

	// Finished jobs fold away like the archive so the tab opens on what is still going; choosing
	// the Done status lists them as before.
	function doneHtml(part, n, ui) {
		var open = !!ui.doneOpen;
		var toggle = foldToggle(
			'aj-arch-toggle aj-done-toggle',
			open,
			escapeHtml(say(BUCKET_LABEL.done)),
			escapeHtml(n),
		);
		return wrap(
			'section',
			'aj-sec aj-done-sec',
			wrap('div', 'aj-arch-head', toggle) + (open ? jobList(part, ui) : ''),
		);
	}

	function chipHtml(attr, key, label, n, on, extra) {
		var count = n != null ? ' <span class="aj-n">' + escapeHtml(n) + '</span>' : '';
		return (
			'<button type="button" class="aj-chip' +
			(on ? ' is-on' : '') +
			(extra || '') +
			'"' +
			dataAttr(attr, escapeHtml(key)) +
			' aria-pressed="' +
			(on ? 'true' : 'false') +
			'">' +
			escapeHtml(label) +
			count +
			'</button>'
		);
	}

	function option(value, label, n, current) {
		var selected = current === value ? ' selected' : '';
		return (
			'<option value="' +
			escapeHtml(value) +
			'"' +
			selected +
			'>' +
			escapeHtml(label) +
			' (' +
			escapeHtml(n) +
			')</option>'
		);
	}

	// One compact row with two native selects: keyboard and screen reader friendly, phones open
	// their own picker, and nothing scrolls sideways in the narrow column.
	function toolbarHtml(data, ui) {
		ui = ui || {};
		var perSource = (data && data.source_counts) || {};
		var perBucket = (data && data.counts) || {};
		var doneIsPartial = data && data.counts_partial && data.counts_partial.done;
		var sourceTotal = 0;
		SOURCE_ORDER.forEach(function (source) {
			sourceTotal += perSource[source] || 0;
		});
		var bucketTotal = 0;
		BUCKET_ORDER.forEach(function (bucket) {
			bucketTotal += perBucket[bucket] || 0;
		});
		var source = ui.source || '';
		var status = ui.filter || '';
		var sourceOptions =
			option('', say('ajobs.srcf.all'), sourceTotal, source) +
			SOURCE_ORDER.map(function (each) {
				return option(each, say(SOURCE_FILTER_LABEL[each]), perSource[each] || 0, source);
			}).join('');
		var statusOptions =
			option('', say('ajobs.all'), bucketTotal + (doneIsPartial ? '+' : ''), status) +
			['running', 'waiting', 'needs_you', 'done']
				.map(function (bucket) {
					var count = (perBucket[bucket] || 0) + (bucket === 'done' && doneIsPartial ? '+' : '');
					return option(bucket, say(BUCKET_LABEL[bucket]), count, status);
				})
				.join('');
		var needsDot =
			(perBucket.needs_you || 0) > 0 && status !== 'needs_you'
				? '<span class="aj-dot" title="' +
					escapeHtml(say('ajobs.b.needs_you')) +
					'" aria-hidden="true"></span>'
				: '';
		return wrap(
			'div',
			'aj-toolbar',
			wrap(
				'label',
				'aj-tb-field',
				wrap('span', 'aj-tb-lbl', escapeHtml(say('ajobs.tb_source'))) +
					'<select class="aj-sel aj-tb-sel aj-src-sel" id="ajSrcSel" aria-label="' +
					escapeHtml(say('ajobs.srcf.label')) +
					'">' +
					sourceOptions +
					'</select>',
			) +
				wrap(
					'label',
					'aj-tb-field',
					wrap('span', 'aj-tb-lbl', escapeHtml(say('ajobs.tb_status')) + needsDot) +
						'<select class="aj-sel aj-tb-sel aj-status-sel" id="ajStatusSel" aria-label="' +
						escapeHtml(say('ajobs.filter')) +
						'">' +
						statusOptions +
						'</select>',
				),
		);
	}

	// ---------------------------------------------------------------------------------------
	// The Assign form
	// ---------------------------------------------------------------------------------------

	function firstWhere(list, test) {
		for (var i = 0; i < (list || []).length; i++) if (test(list[i])) return list[i];
		return undefined;
	}

	// Name of where the result goes, for the select and for the confirm step.
	function destLabel(ui, data, target) {
		var who = ui.verifyFor ? verifierName(ui) : ui.name || '';
		if (!target || target === 'chat') return say('ajobs.dest_chat', { name: who });
		var teamId = target.slice(5);
		var team = firstWhere(data && data.teams, function (each) {
			return each.team_id === teamId;
		});
		return teamLabel(team ? team.name : teamId);
	}
	function verifierName(ui) {
		var agent = firstWhere(ui.agents, function (each) {
			return each.slug === ui.verifier;
		});
		return agent ? agent.name || agent.slug : '';
	}
	function linkTitle(ui) {
		if (ui.verifyFor) return ui.verifyFor.title || ui.verifyFor.id;
		var target = firstWhere(ui.targets, function (each) {
			return each.id === ui.link;
		});
		return target ? target.title : '';
	}

	function fieldLabel(forId, text) {
		return '<label class="aj-field-label" for="' + forId + '">' + escapeHtml(text) + '</label>';
	}
	function errorLine(ui) {
		return ui.assignError
			? '<div class="aj-err" role="alert">' + escapeHtml(ui.assignError) + '</div>'
			: '';
	}
	function helpLine(text, extraClass) {
		return wrap('div', 'aj-help' + (extraClass || ''), escapeHtml(text));
	}

	function verifierPicker(ui) {
		var candidates = ui.agents || [];
		var control = helpLine(say('ajobs.verifier_none'));
		if (candidates.length) {
			control =
				'<select id="ajVerifier" class="aj-sel aj-verifier">' +
				candidates
					.map(function (agent) {
						var selected = agent.slug === ui.verifier ? ' selected' : '';
						return (
							'<option value="' +
							escapeHtml(agent.slug) +
							'"' +
							selected +
							'>' +
							escapeHtml(agent.name || agent.slug) +
							'</option>'
						);
					})
					.join('') +
				'</select>';
		}
		return fieldLabel('ajVerifier', say('ajobs.verifier_label')) + control;
	}

	function linkPicker(ui) {
		var control;
		if (ui.targetsLoading) control = helpLine(say('ajobs.loading'), ' pg-loading');
		else {
			control =
				'<select id="ajLink" class="aj-sel aj-link-sel"><option value="">' +
				escapeHtml(say('ajobs.link_none')) +
				'</option>' +
				(ui.targets || [])
					.map(function (target) {
						var selected = target.id === ui.link ? ' selected' : '';
						var label = say('ajobs.link_option', {
							title: target.title,
							name: target.name || target.slug,
						});
						return (
							'<option value="' +
							escapeHtml(target.id) +
							'"' +
							selected +
							'>' +
							escapeHtml(label) +
							'</option>'
						);
					})
					.join('') +
				'</select>';
		}
		return fieldLabel('ajLink', say('ajobs.link_pick')) + control;
	}

	function destinationPicker(ui, data) {
		var chatSelected = !ui.target || ui.target === 'chat' ? ' selected' : '';
		var teamOptions = ((data && data.teams) || [])
			.map(function (team) {
				var value = 'team:' + team.team_id;
				var selected = ui.target === value ? ' selected' : '';
				return (
					'<option value="' +
					escapeHtml(value) +
					'"' +
					selected +
					'>' +
					escapeHtml(teamLabel(team.name)) +
					'</option>'
				);
			})
			.join('');
		return (
			fieldLabel('ajTarget', say('ajobs.dest_label')) +
			'<select id="ajTarget" class="aj-sel aj-target"><option value="chat"' +
			chatSelected +
			'>' +
			escapeHtml(destLabel(ui, data, 'chat')) +
			'</option>' +
			teamOptions +
			'</select>'
		);
	}

	function assignHtml(ui, data) {
		ui = ui || {};
		// Naota Core takes no jobs of its own (no agent file, no team seat), so it gets no Assign button.
		if (ui.noAssign) return '';
		if (!ui.assignOpen) {
			return button(
				'ws-btn primary aj-assign-open',
				'',
				icon('plus') + escapeHtml(say('ajobs.assign')),
			);
		}
		if (ui.step === 'confirm') return confirmHtml(ui, data);
		var verify = ui.kind === 'verify';
		var forJob = ui.verifyFor;
		var label = forJob
			? say('ajobs.verify_for', { title: forJob.title || forJob.id })
			: say(verify ? 'ajobs.verify_label' : 'ajobs.assign_label', { name: ui.name || '' });
		var kindChoice = '';
		if (!forJob) {
			kindChoice =
				'<div class="aj-kind" role="group" aria-label="' +
				escapeHtml(say('ajobs.kind_label')) +
				'">' +
				chipHtml('data-aj-kind', 'task', say('ajobs.kind_task'), null, !verify) +
				chipHtml('data-aj-kind', 'verify', say('ajobs.kind_verify'), null, verify) +
				'</div>';
		}
		var request =
			fieldLabel('ajText', say('ajobs.req_label')) +
			'<textarea id="ajText" class="aj-text" rows="3" maxlength="4000" placeholder="' +
			escapeHtml(say(verify ? 'ajobs.verify_ph' : 'ajobs.assign_ph')) +
			'">' +
			escapeHtml(ui.draft || '') +
			'</textarea>';
		var criteria =
			fieldLabel('ajCrit', say(verify ? 'ajobs.crit_label_req' : 'ajobs.crit_label')) +
			'<textarea id="ajCrit" class="aj-text aj-crit" rows="2" maxlength="2000" placeholder="' +
			escapeHtml(say('ajobs.crit_ph')) +
			'">' +
			escapeHtml(ui.criteria || '') +
			'</textarea>';
		var buttons =
			button('ws-btn aj-assign-cancel', '', escapeHtml(say('ajobs.cancel_form'))) +
			button('ws-btn primary aj-assign-next', '', escapeHtml(say('ajobs.next_step')));
		return wrap(
			'div',
			'aj-assign',
			wrap('div', 'aj-assign-label', escapeHtml(label)) +
				kindChoice +
				(forJob ? verifierPicker(ui) : '') +
				request +
				criteria +
				(verify && !forJob ? linkPicker(ui) : '') +
				(forJob ? '' : destinationPicker(ui, data)) +
				helpLine(say('ajobs.assign_help')) +
				errorLine(ui) +
				wrap('div', 'aj-acts', buttons),
		);
	}

	// Confirm step: a summary of exactly what will be created, then Confirm or Edit.
	function confirmHtml(ui, data) {
		var verify = ui.kind === 'verify';
		var who = ui.verifyFor ? verifierName(ui) : ui.name || '';
		var summary = [
			say(verify ? 'ajobs.sum_verify_to' : 'ajobs.sum_to', { name: who, text: ui.draft || '' }),
		];
		summary.push(
			ui.criteria ? say('ajobs.sum_crit', { crit: ui.criteria }) : say('ajobs.sum_crit_none'),
		);
		var linked = verify ? linkTitle(ui) : '';
		if (linked) summary.push(say('ajobs.sum_link', { title: linked }));
		summary.push(
			say('ajobs.sum_dest', { dest: destLabel(ui, data, ui.verifyFor ? 'chat' : ui.target) }),
		);
		var heading = escapeHtml(say('ajobs.confirm_label'));
		var lock = ui.sending ? ' disabled' : '';
		var items = summary
			.map(function (line) {
				return '<li>' + escapeHtml(line) + '</li>';
			})
			.join('');
		var buttons =
			button('ws-btn aj-assign-edit', lock, escapeHtml(say('ajobs.edit'))) +
			button(
				'ws-btn primary aj-assign-send',
				lock,
				escapeHtml(say(ui.sending ? 'ajobs.sending' : 'ajobs.confirm')),
			);
		return (
			'<div class="aj-assign aj-confirm" role="group" aria-label="' +
			heading +
			'">' +
			wrap('div', 'aj-assign-label', heading) +
			wrap('ul', 'aj-sum', items) +
			errorLine(ui) +
			wrap('div', 'aj-acts', buttons) +
			'</div>'
		);
	}

	// The chat turn the assistant is running right now. A chat turn is not a queued job, so without
	// this the tab looked empty while the assistant was busy in the chat beside it. `live` is
	// { running, steps, buoc } from app.js (NaotaChatLive); the engine's plan is shown when it made
	// one (chat-steps.js planHtml).
	function liveHtml(live) {
		if (!live || !live.running) return '';
		var steps = typeof window !== 'undefined' ? window.NaotaSteps : null;
		var plan =
			live.buoc && Array.isArray(live.buoc.plan) && live.buoc.plan.length ? live.buoc.plan : null;
		var status = live.steps
			? say('ajobs.live_steps', { n: live.steps })
			: say('ajobs.live_thinking');
		var planHtml =
			plan && steps && steps.planHtml
				? wrap('div', 'steps-plan aj-live-plan', steps.planHtml(plan, true))
				: '';
		var card =
			wrap(
				'div',
				'aj-live-line',
				icon('message-circle') + '<span>' + escapeHtml(status) + '</span>',
			) + planHtml;
		return wrap(
			'section',
			'aj-sec aj-live',
			wrap('h4', 'aj-sec-h', escapeHtml(say('ajobs.live_title'))) +
				wrap('div', 'aj-live-card', card),
		);
	}

	function emptyBody(data, ui, anything) {
		// A running chat turn above already shows the assistant at work: no "no jobs yet" under it.
		if (ui.live && ui.live.running && !anything) return '';
		var key = anything ? 'ajobs.empty_filter' : ui.noAssign ? 'ajobs.empty_core' : 'ajobs.empty';
		return wrap('div', 'aj-empty', escapeHtml(say(key)));
	}

	function groupedBody(jobs, data, ui) {
		return BUCKET_ORDER.map(function (bucket) {
			var part = jobs.filter(function (job) {
				return job.bucket === bucket;
			});
			if (!part.length) return '';
			var n = data.counts && data.counts[bucket] != null ? data.counts[bucket] : part.length;
			if (bucket === 'done') return doneHtml(part, n, ui);
			var heading = wrap(
				'h4',
				'aj-sec-h',
				escapeHtml(say(BUCKET_LABEL[bucket])) + ' <span class="aj-n">' + escapeHtml(n) + '</span>',
			);
			return wrap('section', 'aj-sec', heading + jobList(part, ui));
		}).join('');
	}

	function html(data, ui) {
		ui = ui || {};
		var head = wrap('div', 'aj-head', assignHtml(ui, data)) + liveHtml(ui.live);
		if (ui.note) head += '<div class="aj-note" role="status">' + escapeHtml(ui.note) + '</div>';
		if (!data) {
			var reload = ui.error
				? ' ' + button('ws-btn aj-reload', '', escapeHtml(say('ajobs.reload')))
				: '';
			var waiting = wrap(
				'div',
				'aj-empty',
				escapeHtml(say(ui.error ? 'ajobs.load_err' : 'ajobs.loading')) + reload,
			);
			return wrap('div', 'aj', head + waiting);
		}
		var visible = (data.jobs || []).filter(function (job) {
			if (ui.filter && job.bucket !== ui.filter) return false;
			return !ui.source || job.source === ui.source;
		});
		var sourceErrors = (data.errors || [])
			.map(function (problem) {
				var where = say(SOURCE_LABEL[problem.source] || 'ajobs.src.chat', { name: '' });
				return wrap('div', 'aj-err', escapeHtml(say('ajobs.source_err', { src: where })));
			})
			.join('');
		var counts = data.source_counts || {};
		var anything =
			SOURCE_ORDER.some(function (source) {
				return (counts[source] || 0) > 0;
			}) || (data.jobs || []).length;
		var body;
		if (!visible.length) body = emptyBody(data, ui, anything);
		else if (ui.filter) body = jobList(visible, ui);
		else body = groupedBody(visible, data, ui);
		body += archiveHtml(data.archived || [], ui);
		// Later pages hold finished jobs (they sort last), so no "See more" under a folded Done.
		var doneFolded =
			!ui.filter &&
			!ui.doneOpen &&
			visible.some(function (job) {
				return job.bucket === 'done';
			});
		var more = '';
		if (data.next && !doneFolded) {
			more = button(
				'ws-btn aj-more',
				ui.loadingMore ? ' disabled' : '',
				escapeHtml(say(ui.loadingMore ? 'ajobs.loading' : 'ajobs.more')),
			);
		}
		var footKey = data.board === 'off' ? 'ajobs.foot_off' : 'ajobs.foot';
		var foot = wrap('div', 'aj-foot', escapeHtml(say(footKey, { n: data.max_workers || 2 })));
		return wrap('div', 'aj', head + toolbarHtml(data, ui) + sourceErrors + body + more + foot);
	}

	// Job badge on an assistant's card (Partners page): Doing and Needs you, apart from the Auto switch.
	function badgeHtml(counts) {
		if (!counts || (!counts.running && !counts.needs_you)) return '';
		var label = escapeHtml(
			say('ajobs.badge_aria', { running: counts.running || 0, needs: counts.needs_you || 0 }),
		);
		// Said in WORDS ("Needs you 1", "Doing 2"). The old hand icon sat next to the pin and was read
		// as "pinned hand", which meant nothing to anyone.
		var needs = counts.needs_you
			? wrap('span', 'ws-jb-need', escapeHtml(say('ajobs.chip_needs', { n: counts.needs_you })))
			: '';
		var running = counts.running
			? wrap('span', 'ws-jb-run', escapeHtml(say('ajobs.chip_running', { n: counts.running })))
			: '';
		return (
			'<span class="ws-jb" role="img" aria-label="' +
			label +
			'" title="' +
			label +
			'">' +
			needs +
			running +
			'</span>'
		);
	}

	// The dot on an assistant's avatar, one state, most urgent first: red needs you (blocked, to
	// review, or failed in the last day), blue working, orange queued, green finished in the last
	// day. Nothing at all: no dot.
	function statusOf(counts) {
		if (!counts) return '';
		if (counts.needs_you || counts.failed) return 'need';
		if (counts.running) return 'run';
		if (counts.waiting) return 'wait';
		return counts.done ? 'done' : '';
	}
	var DOT_LABEL = {
		need: 'ajobs.dot_need',
		run: 'ajobs.dot_run',
		wait: 'ajobs.dot_wait',
		done: 'ajobs.dot_done',
	};
	function statusText(counts) {
		var state = statusOf(counts);
		if (!state) return '';
		var n;
		if (state === 'need') n = (counts.needs_you || 0) + (counts.failed || 0);
		else if (state === 'run') n = counts.running;
		else if (state === 'wait') n = counts.waiting;
		else n = counts.done;
		return say(DOT_LABEL[state], { n: n || 0 });
	}

	function readDoneOpen() {
		try {
			return typeof localStorage !== 'undefined' && localStorage.getItem(DONE_OPEN_STORAGE) === '1';
		} catch (e) {
			return false;
		}
	}

	function newNonce() {
		try {
			if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
		} catch (e) {
			// older browsers: fall through to the hand made id
		}
		return 'n' + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
	}

	function changed() {
		try {
			window.dispatchEvent(new CustomEvent('naota:agent-jobs-changed'));
		} catch (e) {
			// no window under node
		}
	}

	// Response of a POST as { ok, j, status }; a body that is not JSON counts as {}.
	function settle(response) {
		return response
			.json()
			.catch(function () {
				return {};
			})
			.then(function (body) {
				return { ok: response.ok && body.ok !== false, j: body, status: response.status };
			});
	}

	function errorOf(res) {
		return say('ajobs.action_err', { e: (res.j && res.j.error) || '' });
	}

	// ---------------------------------------------------------------------------------------
	// Mounting on the page
	// ---------------------------------------------------------------------------------------
	// opts: { slug, name, brain: () => string, agents: () => [{slug, name}] (the OTHER assistants,
	//         to pick a verifier), liveTurn, noAssign, openChat(sessionId), openTeam(teamId, taskId),
	//         openWorkflow(slug, sessionId), openWork(taskId) }
	function mount(host, opts) {
		if (!host) return null;
		var st = {
			data: null,
			nonce: '',
			ui: {
				filter: '',
				source: '',
				assignOpen: false,
				step: 'edit',
				kind: 'task',
				draft: '',
				criteria: '',
				target: 'chat',
				link: '',
				verifier: '',
				verifyFor: null,
				targets: null,
				name: opts.name,
				cancelling: {},
				busy: {},
				canVerify: true,
				agents: [],
				noAssign: !!opts.noAssign,
				doneOpen: readDoneOpen(),
				askBox: {},
				askDraft: {},
				askErr: {},
			},
		};
		var ui = st.ui;
		var alive = true;
		var generation = 0;
		var reloadTimer = null;
		var pollTimer = null;
		var enc = encodeURIComponent;

		function otherAgents() {
			try {
				return (opts.agents ? opts.agents() : []) || [];
			} catch (e) {
				return [];
			}
		}
		function liveTurn() {
			try {
				return opts.liveTurn ? opts.liveTurn() : null;
			} catch (e) {
				return null;
			}
		}
		function focusedInside() {
			var focused = typeof document !== 'undefined' ? document.activeElement : null;
			return focused && host.contains && host.contains(focused) ? focused : null;
		}

		// Redraw everything, then give focus (and the caret) back to the field that had it.
		function draw() {
			if (!alive || !host.isConnected) return;
			ui.agents = otherAgents();
			ui.live = liveTurn();
			ui.canVerify = ui.agents.length > 0;
			var focused = focusedInside();
			var focusId = focused && focused.id ? focused.id : '';
			var caret =
				focusId && focused.selectionStart != null
					? [focused.selectionStart, focused.selectionEnd]
					: null;
			host.innerHTML = html(st.data, ui);
			if (!focusId || !host.querySelector) return;
			var again = host.querySelector('#' + focusId);
			if (!again) return;
			again.focus();
			if (caret) {
				try {
					again.setSelectionRange(caret[0], caret[1]);
				} catch (e) {
					// not a text field
				}
			}
		}

		function listUrl(cursor, limit) {
			var url =
				'/agents/' +
				enc(opts.slug) +
				'/jobs?brain=' +
				enc(opts.brain()) +
				'&source=' +
				enc(ui.source || 'all') +
				'&bucket=' +
				enc(ui.filter || '') +
				'&limit=' +
				limit;
			return cursor ? url + '&cursor=' + enc(cursor) : url;
		}

		// keepCount: a live reload keeps as many jobs as are on screen instead of falling back to page one.
		function load(keepCount) {
			var slugAtStart = opts.slug;
			var ticket = ++generation;
			var onScreen = keepCount && st.data ? (st.data.jobs || []).length : 0;
			var limit = Math.min(100, Math.max(PAGE_SIZE, onScreen));
			return fetch(listUrl('', limit))
				.then(function (response) {
					return response.json();
				})
				.then(
					function (body) {
						if (!alive || slugAtStart !== opts.slug || ticket !== generation) return;
						if (body && body.ok) {
							st.data = body;
							ui.error = false;
						} else ui.error = true;
						draw();
					},
					function () {
						if (!alive || ticket !== generation) return;
						ui.error = true;
						draw();
					},
				);
		}

		function loadMore() {
			if (!st.data || !st.data.next || ui.loadingMore) return;
			var ticket = generation;
			var slugAtStart = opts.slug;
			ui.loadingMore = true;
			draw();
			fetch(listUrl(st.data.next, PAGE_SIZE))
				.then(function (response) {
					return response.json();
				})
				.then(
					function (body) {
						ui.loadingMore = false;
						if (!alive || slugAtStart !== opts.slug || ticket !== generation) return;
						if (!body || !body.ok) {
							ui.note = say('ajobs.load_err');
							draw();
							return;
						}
						var known = {};
						var current = st.data.jobs || [];
						current.forEach(function (job) {
							known[job.id] = true;
						});
						var fresh = (body.jobs || []).filter(function (job) {
							return !known[job.id];
						});
						st.data.jobs = current.concat(fresh);
						st.data.next = body.next;
						st.data.counts = body.counts;
						st.data.source_counts = body.source_counts;
						draw();
					},
					function () {
						ui.loadingMore = false;
						ui.note = say('ajobs.net_err');
						draw();
					},
				);
		}

		// While the owner types in the Assign form (or composes with an IME), a full redraw would eat
		// characters or move the caret: put the reload off until they leave it. Closing the form reloads.
		function typing() {
			var focused = focusedInside();
			return (
				ui.assignOpen ||
				!!host._ajComposing ||
				!!(focused && /^(TEXTAREA|INPUT|SELECT)$/.test(focused.tagName))
			);
		}

		function schedule() {
			if (!alive) return;
			if (reloadTimer) clearTimeout(reloadTimer);
			reloadTimer = setTimeout(reloadWhenFree, RELOAD_DELAY_MS);
		}
		function reloadWhenFree() {
			reloadTimer = null;
			if (!alive || !host.isConnected) return;
			if (typing()) return schedule();
			load(true);
		}

		function loadTargets() {
			ui.targetsLoading = true;
			draw();
			var url = '/agents/' + enc(opts.slug) + '/jobs/verify-targets?brain=' + enc(opts.brain());
			fetch(url)
				.then(function (response) {
					return response.json();
				})
				.then(
					function (body) {
						ui.targetsLoading = false;
						ui.targets = (body && body.ok && body.items) || [];
						draw();
					},
					function () {
						ui.targetsLoading = false;
						ui.targets = [];
						draw();
					},
				);
		}

		function jsonPost(url, payload) {
			return fetch(url, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(payload || {}),
			}).then(settle);
		}
		function postForm(url, fields) {
			var form = new FormData();
			Object.keys(fields).forEach(function (name) {
				form.append(name, fields[name]);
			});
			return fetch(url, { method: 'POST', body: form }).then(function (response) {
				return settle(response).then(function (res) {
					return { ok: res.ok, j: res.j };
				});
			});
		}

		// Archive, restore or delete jobs (state '' restores).
		function markJobs(ids, state) {
			var payload = { brain: opts.brain(), ids: ids, state: state };
			return jsonPost('/jobs/marks', payload).then(function (res) {
				if (!res.ok) {
					ui.note = say('ajobs.mark_err');
					draw();
					return;
				}
				changed();
				load(true);
			});
		}

		function byId(id) {
			return firstWhere(st.data && st.data.jobs, function (job) {
				return job.id === id;
			});
		}

		// After an action: show `note`, tell the other views, reload in place.
		function finish(note) {
			ui.note = note;
			changed();
			load(true);
		}
		function networkDown(clear) {
			return function () {
				clear();
				ui.note = say('ajobs.net_err');
				draw();
			};
		}

		function cancelJob(job) {
			var how = job.cancel || {};
			if (
				typeof confirm === 'function' &&
				!confirm(say('ajobs.cancel_confirm', { title: titleText(job) }))
			)
				return;
			ui.cancelling[job.id] = true;
			draw();
			var brainQuery = enc(opts.brain());
			var request;
			if (how.kind === 'team') {
				request = jsonPost(
					'/teams/' +
						enc(how.team_id) +
						'/tasks/' +
						enc(how.task_id) +
						'/cancel?brain=' +
						brainQuery,
				);
			} else if (how.kind === 'kanban') {
				request = postForm('/kanban/task/cancel', { id: how.task_id, brain: opts.brain() });
			} else if (how.kind === 'goal') {
				request = jsonPost('/goals/' + enc(how.goal_id) + '/commands?brain=' + brainQuery, {
					command: 'cancel',
					expected_revision: how.revision,
				});
			} else return;
			var clear = function () {
				delete ui.cancelling[job.id];
			};
			request.then(function (res) {
				clear();
				var error = (res.j && res.j.error) || '';
				finish(
					res.ok
						? say('ajobs.cancelled_note', { title: titleText(job) })
						: say('ajobs.cancel_err', { e: error }),
				);
			}, networkDown(clear));
		}

		// One decision on a Needs you card, through the routes the Tasks page uses. `what`: send (the
		// card's text box: an answer, a fix note or a change request), accept, approve, grant, retry.
		var ASK_DONE = {
			answer: 'ajobs.ask.ok.answer',
			fix: 'ajobs.ask.ok.fix',
			change: 'ajobs.ask.ok.change',
			accept: 'ajobs.ask.ok.accept',
			approve: 'ajobs.ask.ok.approve',
			grant: 'ajobs.ask.ok.grant',
			retry: 'ajobs.ask.ok.retry',
		};
		function askRequest(what, ask, text, brain) {
			var id = ask.task_id;
			switch (what) {
				case 'answer':
					if (ask.via === 'answer')
						return postForm('/kanban/task/answer', { id: id, answer: text, brain: brain });
					return postForm('/kanban/task/followup', { id: id, text: text, brain: brain });
				case 'change':
					return postForm('/kanban/task/followup', { id: id, text: text, brain: brain });
				case 'fix':
					return postForm('/kanban/task/acceptance', {
						id: id,
						decision: 'fix',
						note: text,
						brain: brain,
					});
				case 'accept':
					return postForm('/kanban/task/acceptance', { id: id, decision: 'accept', brain: brain });
				case 'approve':
					return postForm('/kanban/task/move', { id: id, status: 'done', brain: brain });
				case 'grant':
					return postForm('/kanban/task/grant', { id: id, brain: brain });
				case 'retry':
					return postForm('/kanban/task/retry', { id: id, brain: brain });
				default:
					return null;
			}
		}
		function askDo(job, what) {
			var ask = job.ask || {};
			var brain = opts.brain();
			if (!ask.task_id || ui.busy[job.id]) return;
			var text = String(ui.askDraft[job.id] || '').trim();
			if (what === 'send') what = boxOf(job, ui);
			if ((what === 'answer' || what === 'change') && !text) {
				ui.askErr[job.id] = say('ajobs.ask.need_text');
				draw();
				var field = host.querySelector && host.querySelector('#' + boxId(job));
				if (field && field.focus) field.focus();
				return;
			}
			if (
				what === 'grant' &&
				typeof confirm === 'function' &&
				!confirm(say('kanban.confirm_grant'))
			)
				return;
			var request = askRequest(what, ask, text, brain);
			if (!request) return;
			ui.busy[job.id] = true;
			delete ui.askErr[job.id];
			draw();
			request.then(
				function (res) {
					delete ui.busy[job.id];
					if (!res.ok) {
						ui.askErr[job.id] = errorOf(res);
						draw();
						return;
					}
					delete ui.askDraft[job.id];
					delete ui.askBox[job.id];
					// Queued is not running: with AI self-running off the job only waits, so say so.
					var queuedOnly =
						res.j && res.j.orchestration === 'off' && what !== 'accept' && what !== 'approve';
					var note = say(ASK_DONE[what], { title: cleanTitle(titleText(job), opts.name) });
					finish(queuedOnly ? note + ' ' + say('ajobs.ask.ok_board_off') : note);
				},
				function () {
					delete ui.busy[job.id];
					ui.askErr[job.id] = say('ajobs.net_err');
					draw();
				},
			);
		}

		// AI self-running is off: switch it on for the brain (the Tasks page switch), or run one job now.
		function turnOn() {
			ui.busy.orch = true;
			draw();
			var clear = function () {
				delete ui.busy.orch;
			};
			postForm('/kanban/orchestration', { mode: 'auto', brain: opts.brain() }).then(function (res) {
				clear();
				finish(res.ok ? say('ajobs.wait.ok_on') : errorOf(res));
			}, networkDown(clear));
		}
		function startJob(job) {
			var taskId = job.start && job.start.task_id;
			if (!taskId || ui.busy[job.id]) return;
			ui.busy[job.id] = true;
			draw();
			var clear = function () {
				delete ui.busy[job.id];
			};
			postForm('/kanban/run', { id: taskId, brain: opts.brain() }).then(function (res) {
				clear();
				finish(
					res.ok
						? say('ajobs.wait.ok_run', { title: cleanTitle(titleText(job), opts.name) })
						: errorOf(res),
				);
			}, networkDown(clear));
		}

		function resumeJob(job) {
			var resume = job.resume || {};
			ui.busy[job.id] = true;
			draw();
			var clear = function () {
				delete ui.busy[job.id];
			};
			var url = '/goals/' + enc(resume.goal_id) + '/commands?brain=' + enc(opts.brain());
			jsonPost(url, { command: 'resume', expected_revision: resume.revision }).then(function (res) {
				clear();
				var key = resume.label === 'retry' ? 'ajobs.retried_note' : 'ajobs.resumed_note';
				finish(res.ok ? say(key, { title: titleText(job) }) : errorOf(res));
			}, networkDown(clear));
		}

		function prioJob(job) {
			var priority = job.priority || {};
			ui.busy[job.id] = true;
			draw();
			var clear = function () {
				delete ui.busy[job.id];
			};
			var url =
				'/teams/' +
				enc(priority.team_id) +
				'/queue/' +
				enc(priority.task_id) +
				'/priority?brain=' +
				enc(opts.brain());
			jsonPost(url, { on: !!priority.on, expected_queue_version: priority.version }).then(function (
				res,
			) {
				clear();
				if (res.ok) ui.note = '';
				else if (res.j && res.j.code === 'queue_changed') ui.note = say('ajobs.queue_changed');
				else ui.note = errorOf(res);
				load(true);
			}, networkDown(clear));
		}

		function onKey(event) {
			var field = event.target;
			if (!field || !field.classList || !field.classList.contains('aj-ask-ta')) return;
			var job = byId(field.dataset.ajAskTa);
			if (!job) return;
			if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
				event.preventDefault();
				askDo(job, 'send');
				return;
			}
			if (event.key === 'Escape' && boxOf(job, ui) !== 'answer') {
				delete ui.askBox[job.id];
				draw();
			}
		}

		function resetForm() {
			st.nonce = '';
			Object.assign(ui, {
				assignOpen: false,
				step: 'edit',
				kind: 'task',
				draft: '',
				criteria: '',
				target: 'chat',
				link: '',
				verifyFor: null,
				verifier: '',
				assignError: '',
			});
		}
		function openForm(jobToVerify) {
			resetForm();
			ui.assignOpen = true;
			ui.note = '';
			if (jobToVerify) {
				ui.kind = 'verify';
				ui.verifyFor = { id: jobToVerify.id, title: titleText(jobToVerify) };
				ui.link = jobToVerify.id;
				var candidates = otherAgents();
				ui.verifier = candidates.length ? candidates[0].slug : '';
			}
			draw();
			var field = host.querySelector && host.querySelector('.aj-text');
			if (field && field.focus) field.focus();
		}
		function validate() {
			if (!String(ui.draft || '').trim()) return say('ajobs.need_text');
			if (ui.kind === 'verify' && !String(ui.criteria || '').trim()) return say('ajobs.need_crit');
			if (ui.verifyFor && !ui.verifier) return say('ajobs.need_verifier');
			return '';
		}
		function send() {
			var problem = validate();
			if (problem) {
				ui.step = 'edit';
				ui.assignError = problem;
				draw();
				return;
			}
			// A resend after a dropped connection reuses the code, so the server returns the same job.
			if (!st.nonce) st.nonce = newNonce();
			ui.sending = true;
			ui.assignError = '';
			draw();
			var forOther = !!ui.verifyFor;
			var slug = forOther ? ui.verifier : opts.slug;
			var payload = {
				text: String(ui.draft).trim(),
				criteria: String(ui.criteria || '').trim(),
				nonce: st.nonce,
				kind: ui.kind,
				target: forOther ? 'chat' : ui.target || 'chat',
			};
			if (ui.kind === 'verify' && ui.link) payload.link = ui.link;
			var who = forOther ? verifierName(ui) : opts.name;
			jsonPost('/agents/' + enc(slug) + '/jobs?brain=' + enc(opts.brain()), payload).then(
				function (res) {
					ui.sending = false;
					var body = res.j || {};
					if (!res.ok) {
						ui.assignError = body.error || say('ajobs.net_err');
						draw();
						return;
					}
					var toTeam = String(payload.target).indexOf('team:') === 0;
					resetForm();
					var note;
					if (toTeam) note = say('ajobs.assigned_team');
					else if (forOther) note = say('ajobs.assigned_other', { name: who });
					else note = say(body.board === 'off' ? 'ajobs.assigned_off' : 'ajobs.assigned');
					finish(note);
				},
				function () {
					ui.sending = false;
					ui.assignError = say('ajobs.net_err');
					draw();
				},
			);
		}

		function goTo(page) {
			if (typeof window !== 'undefined' && window.NaotaNav && window.NaotaNav.go)
				window.NaotaNav.go(page);
		}
		function openTarget(target) {
			if (!target) return;
			if (target.kind === 'team' && opts.openTeam) opts.openTeam(target.team_id, target.task_id);
			else if (target.kind === 'workflow') {
				if (opts.openWorkflow) opts.openWorkflow(target.slug, target.session_id || '');
			} else if (target.kind === 'chat' && target.session_id && opts.openChat)
				opts.openChat(target.session_id);
			// Reminders and loops live on the Tasks page, where they are switched, edited or run now.
			else if (target.kind === 'tasks') goTo('tasks');
			else if (opts.openWork) opts.openWork(target.task_id);
		}

		// Form fields that only store their value; editing any of them (but the ask box) drops the nonce.
		var FORM_FIELDS = [
			['aj-crit', 'criteria'],
			['aj-text', 'draft'],
			['aj-target', 'target'],
			['aj-link-sel', 'link'],
			['aj-verifier', 'verifier'],
		];
		function onInput(event) {
			var field = event.target;
			var classes = field && field.classList;
			if (!classes) return;
			var isSource = classes.contains('aj-src-sel');
			if (isSource || classes.contains('aj-status-sel')) {
				// A select fires both input and change: act once, on change.
				if (event.type === 'input') return;
				if (isSource) ui.source = field.value;
				else ui.filter = field.value;
				draw();
				load(false);
				return;
			}
			if (classes.contains('aj-ask-ta')) {
				ui.askDraft[field.dataset.ajAskTa] = field.value;
				return;
			}
			for (var i = 0; i < FORM_FIELDS.length; i++) {
				if (classes.contains(FORM_FIELDS[i][0])) {
					ui[FORM_FIELDS[i][1]] = field.value;
					st.nonce = '';
					return;
				}
			}
		}

		function withJob(id, action) {
			var job = byId(id);
			if (job) action(job);
		}

		function onAskButton(job, data) {
			if (data.ajAskBox) {
				ui.askBox[job.id] = askKind(job) === 'check' ? 'fix' : 'change';
				delete ui.askErr[job.id];
				draw();
				var field = host.querySelector && host.querySelector('#' + boxId(job));
				if (field && field.focus) field.focus();
				return;
			}
			if (data.ajAskClose) {
				delete ui.askBox[job.id];
				delete ui.askErr[job.id];
				draw();
				return;
			}
			var what = 'retry';
			if (data.ajAskSend) what = 'send';
			else if (data.ajAskAccept) what = 'accept';
			else if (data.ajAskApprove) what = 'approve';
			else if (data.ajAskGrant) what = 'grant';
			askDo(job, what);
		}

		// Buttons recognised by a class name, in the order they are tested.
		var CLASS_ACTIONS = [
			[
				'aj-assign-open',
				function () {
					openForm(null);
				},
			],
			[
				'aj-assign-cancel',
				function () {
					resetForm();
					draw();
				},
			],
			[
				'aj-assign-next',
				function () {
					var problem = validate();
					ui.assignError = problem;
					if (!problem) ui.step = 'confirm';
					draw();
				},
			],
			[
				'aj-assign-edit',
				function () {
					ui.step = 'edit';
					draw();
				},
			],
			['aj-assign-send', send],
			[
				'aj-reload',
				function () {
					ui.error = false;
					draw();
					load(false);
				},
			],
			['aj-more', loadMore],
		];

		function onClick(event) {
			var target = event.target.closest ? event.target.closest('button') : null;
			if (!target || !host.contains(target)) return;
			var data = target.dataset || {};
			if (data.ajKind !== undefined) {
				ui.kind = data.ajKind === 'verify' ? 'verify' : 'task';
				st.nonce = '';
				ui.assignError = '';
				if (ui.kind === 'verify' && ui.targets == null && !ui.targetsLoading) loadTargets();
				else draw();
				return;
			}
			for (var i = 0; i < CLASS_ACTIONS.length; i++) {
				if (target.classList.contains(CLASS_ACTIONS[i][0])) {
					CLASS_ACTIONS[i][1]();
					return;
				}
			}
			if (data.ajArchive) return void markJobs([data.ajArchive], 'archived');
			if (data.ajUnarchive) return void markJobs([data.ajUnarchive], '');
			if (data.ajDelete) return void markJobs([data.ajDelete], 'deleted');
			if (target.classList.contains('aj-done-toggle')) {
				ui.doneOpen = !ui.doneOpen;
				try {
					localStorage.setItem(DONE_OPEN_STORAGE, ui.doneOpen ? '1' : '0');
				} catch (e) {
					// private window: the choice just is not remembered
				}
				draw();
				return;
			}
			if (target.classList.contains('aj-arch-toggle')) {
				ui.archOpen = !ui.archOpen;
				draw();
				return;
			}
			if (target.classList.contains('aj-arch-clear')) {
				var everyId = ((st.data && st.data.archived) || []).map(function (job) {
					return job.id;
				});
				if (!everyId.length) return;
				var question = say('ajobs.archive_clear_confirm', { n: everyId.length });
				if (typeof window === 'undefined' || window.confirm(question)) markJobs(everyId, 'deleted');
				return;
			}
			if (data.ajOrchOn) {
				if (!ui.busy.orch) turnOn();
				return;
			}
			if (data.ajStart) return void withJob(data.ajStart, startJob);
			var askJob = byId(
				data.ajAskSend ||
					data.ajAskAccept ||
					data.ajAskApprove ||
					data.ajAskGrant ||
					data.ajAskRetry ||
					data.ajAskBox ||
					data.ajAskClose ||
					'',
			);
			if (askJob) return void onAskButton(askJob, data);
			if (data.ajCancel) return void withJob(data.ajCancel, cancelJob);
			if (data.ajResume) return void withJob(data.ajResume, resumeJob);
			if (data.ajFix === 'models') return void goTo('models');
			if (data.ajPrio) return void withJob(data.ajPrio, prioJob);
			if (data.ajVerify) return void withJob(data.ajVerify, openForm);
			if (data.ajLink) {
				return void withJob(data.ajLink, function (job) {
					if (job.link) openTarget(job.link.open);
				});
			}
			if (data.ajOpen) {
				withJob(data.ajOpen, function (job) {
					openTarget(job.open);
				});
			}
		}

		// `host` outlives many mounts (switching assistant or tab). Its listeners are attached ONCE
		// and forward to the live mount; stacking them would send one Assign several times and ask
		// one Cancel question several times.
		host._ajActive = { input: onInput, click: onClick, key: onKey };
		if (!host._ajWired) {
			host._ajWired = true;
			var forward = function (handler) {
				return function (event) {
					var active = host._ajActive;
					if (active && active[handler]) active[handler](event);
				};
			};
			host.addEventListener('input', forward('input'));
			host.addEventListener('change', forward('input'));
			host.addEventListener('click', forward('click'));
			host.addEventListener('keydown', forward('key'));
			host.addEventListener('compositionstart', function () {
				host._ajComposing = true;
			});
			host.addEventListener('compositionend', function () {
				host._ajComposing = false;
			});
		}
		var thisMount = host._ajActive;

		// Live updates: app events are coalesced, then the list reloads in place. Removed in destroy.
		var APP_EVENTS = [
			'naota:team-event',
			'naota:resonance-agents-changed',
			'naota:sessions-changed',
			'naota:agent-jobs-changed',
		];
		var canListen = typeof window !== 'undefined' && window.addEventListener;
		// Switching to another chat (reason "open") adds no job, so it causes no reload.
		var onAppEvent = function (event) {
			var justOpened = event && event.detail && event.detail.reason === 'open';
			if (!justOpened) schedule();
		};
		if (canListen) {
			APP_EVENTS.forEach(function (name) {
				window.addEventListener(name, onAppEvent);
			});
		}
		// A step of the chat turn beside: redraw only, no server call, and not while the owner types.
		// When the turn ends its card goes and the list reloads, since the turn may have queued a job.
		var turnWasLive = false;
		var onTurn = function () {
			if (!alive || typing()) return;
			var turn = liveTurn();
			var liveNow = !!(turn && turn.running);
			if (liveNow || turnWasLive) draw();
			if (turnWasLive && !liveNow) schedule();
			turnWasLive = liveNow;
		};
		if (canListen) window.addEventListener('naota:chat-turn', onTurn);
		if (typeof setInterval === 'function') {
			pollTimer = setInterval(function () {
				var hidden = typeof document !== 'undefined' && document.hidden;
				if (!hidden) schedule();
			}, POLL_EVERY_MS);
			// Under node (tests) the poll must not keep the process alive.
			if (pollTimer && pollTimer.unref) pollTimer.unref();
		}
		draw();
		load(false);

		function destroy() {
			alive = false;
			if (host._ajActive === thisMount) host._ajActive = null;
			if (reloadTimer) {
				clearTimeout(reloadTimer);
				reloadTimer = null;
			}
			if (pollTimer) {
				clearInterval(pollTimer);
				pollTimer = null;
			}
			if (canListen && window.removeEventListener) {
				APP_EVENTS.forEach(function (name) {
					window.removeEventListener(name, onAppEvent);
				});
				window.removeEventListener('naota:chat-turn', onTurn);
			}
		}

		return {
			reload: function () {
				return load(true);
			},
			state: function () {
				return st;
			},
			schedule: schedule,
			destroy: destroy,
		};
	}

	// Badges for the whole brain: GET /agents/jobs/counts -> { slug: {running, needs_you} }; null on
	// any error so the caller keeps what it had.
	function loadCounts(brain) {
		return fetch('/agents/jobs/counts?brain=' + encodeURIComponent(brain))
			.then(function (response) {
				return response.json();
			})
			.then(
				function (body) {
					return body && body.ok ? body.counts || {} : null;
				},
				function () {
					return null;
				},
			);
	}

	var api = {
		html: html,
		liveHtml: liveHtml,
		jobHtml: jobHtml,
		askHtml: askHtml,
		askKind: askKind,
		waitHtml: waitHtml,
		cleanTitle: cleanTitle,
		shortPaths: shortPaths,
		waitText: waitText,
		toolbarHtml: toolbarHtml,
		assignHtml: assignHtml,
		confirmHtml: confirmHtml,
		titleText: titleText,
		outcomeText: outcomeText,
		resultText: resultText,
		badgeHtml: badgeHtml,
		archiveHtml: archiveHtml,
		doneHtml: doneHtml,
		whenText: whenText,
		repeatText: repeatText,
		statusOf: statusOf,
		statusText: statusText,
		nextText: nextText,
		reasonText: reasonText,
		relTime: relTime,
		mount: mount,
		loadCounts: loadCounts,
		RELOAD_MS: RELOAD_DELAY_MS,
		setStrings: function (table) {
			strings = table || {};
		},
	};
	if (typeof window !== 'undefined') window.NaotaAgentJobs = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
