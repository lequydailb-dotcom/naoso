/* Each assistant's judge (T3 part J): the history of speak / wait / silent decisions, with buttons to correct them.

   Design: team-adaptive sections 7.6 and 10; doc team-chat-t3-judge.

   Shown in two places:
   - The assistant card: the "judge" part of the pulse panel (part P serves `GET /agents/{slug}/pulse` and each part
     draws itself) through `window.NaotaPulseParts.push({name: "judge", render})`. Without part P the array just
     waits, no error.
   - A member row in the Team drawer (teams.js): the `.agj-host[data-judge-slug][data-judge-ctx]` box, which
     `hydrate(root)` fills from `GET /agents/{slug}/judge?context_ref=team:<id>` for exactly that team.

   "Should have spoken" / "Should stay silent (interrupting)" call `POST /agents/{slug}/judge/label`. Success is
   announced only AFTER the server answers 200; on failure the reason is shown and the old state stays. A silent
   decision with no message still gets a row to correct (no fake message is made just to hang an emoji on).

   The *Html functions and postLabel touch no DOM, so the tests run them under node. */
(function () {
	'use strict';

	// Asked on every call: node tests define and drop a fake window after this file has loaded.
	function hasWindow() {
		return typeof window !== 'undefined';
	}

	function tw(key, vars) {
		if (hasWindow() && window.t) return window.t(key, vars);
		try {
			var text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}

	// A <div class="cls"> holding escaped text.
	function line(cls, text) {
		return '<div class="' + cls + '">' + esc(text) + '</div>';
	}

	// The "i" button (info-tip.js) hides the explanation behind a button beside the title; without it (node tests)
	// the explanation is drawn inline.
	function infoTip() {
		return hasWindow() && window.NaotaInfo ? window.NaotaInfo : null;
	}

	function infoBtn() {
		var tip = infoTip();
		return tip ? tip.btn(tw('info.more')) : '';
	}

	function infoBody(html) {
		var tip = infoTip();
		return tip ? tip.body(html) : '<div class="info-body">' + html + '</div>';
	}

	// Keys are spelled out IN FULL so the i18n checker can read every one of them.
	var VERDICT_KEY = {
		speak: 'judge.verdict.speak',
		wait: 'judge.verdict.wait',
		silent: 'judge.verdict.silent',
	};
	var KIND_KEY = {
		direct: 'judge.kind.direct',
		message: 'judge.kind.message',
		related: 'judge.kind.related',
		wait: 'judge.kind.wait',
		proactive: 'judge.kind.proactive',
		clarify: 'judge.kind.clarify',
	};
	var CODE_KEY = {
		no_signal: 'judge.code.no_signal',
		code_only: 'judge.code.code_only',
		policy_error: 'judge.code.policy_error',
		timeout: 'judge.code.timeout',
		bad_json: 'judge.code.bad_json',
		engine_unavailable: 'judge.code.engine_unavailable',
		judge_busy: 'judge.code.judge_busy',
		judge_cap: 'judge.code.judge_cap',
		server_ceiling: 'judge.code.server_ceiling',
		below_threshold: 'judge.code.below_threshold',
		not_selected: 'judge.code.not_selected',
		k_zero: 'judge.code.k_zero',
		batch_full: 'judge.code.batch_full',
		rejudge_limit: 'judge.code.rejudge_limit',
		wait_expired: 'judge.code.wait_expired',
		depth_limit: 'judge.code.depth_limit',
		loop: 'judge.code.loop',
		waiting_quota: 'judge.code.waiting_quota',
		no_sender: 'judge.code.no_sender',
		turn_blocked: 'judge.code.turn_blocked',
		model_silent: 'judge.code.model_silent',
		wait_cancelled: 'judge.code.wait_cancelled',
		react_only: 'judge.code.react_only',
	};
	var EFFECT_KEY = {
		applied: 'judge.effect.applied',
		stored_only: 'judge.effect.stored_only',
		stored_before_resume: 'judge.effect.stored_before_resume',
		stored_direct: 'judge.effect.stored_direct',
	};
	var LABEL_KEY = {
		should_speak: 'judge.label.should_speak',
		should_silent: 'judge.label.should_silent',
	};
	var LABELS = ['should_speak', 'should_silent'];

	// Translate through `table` when the value has a key there, otherwise `fallback`.
	function keyed(table, value, fallback) {
		return table[value] ? tw(table[value]) : fallback;
	}

	function num(value) {
		if (value === null || value === undefined || isNaN(Number(value))) return '';
		return Number(value).toFixed(2);
	}

	function reactionsModule() {
		if (hasWindow() && window.NaotaReactions) return window.NaotaReactions;
		if (typeof require === 'undefined') return null;
		try {
			return require('./reactions.js');
		} catch (e) {
			return null;
		}
	}

	// The emoji the judge had this assistant put on the message, or the one it wanted to when the team's cap stopped
	// it. The emoji itself comes from reactions.js, the one file allowed to hold the six emoji characters.
	function reactLine(d) {
		var reactions = reactionsModule();
		var features = d.features || {};
		var placed = d.reacted || features.reacted || '';
		var wanted = d.react || features.react;
		var capped = !placed && wanted && features.react_skipped === 'react_cap' ? wanted : '';
		var found = reactions && reactions.emojiOf ? reactions.emojiOf(placed || capped) : null;
		if (!found) return '';
		var key = placed ? 'judge.reacted' : 'judge.react_full';
		return line('agj-sub agj-react', tw(key, { emoji: found.emoji }));
	}

	function when(ts) {
		if (!ts) return '';
		try {
			return new Date(Number(ts) * 1000).toLocaleString();
		} catch (e) {
			return '';
		}
	}

	function ctxTitle(c) {
		if (String(c.context_ref || '').indexOf('dm:') === 0) return tw('judge.ctx_dm');
		if (!c.label) return tw('judge.ctx_team_unnamed');
		return tw('judge.ctx_team', { name: c.label });
	}

	function span(cls, text) {
		return '<span class="' + cls + '">' + esc(text) + '</span>';
	}

	function headHtml(d) {
		var kind = keyed(KIND_KEY, d.kind, '');
		var parts = [
			'<span class="agj-verdict agj-v-' + esc(d.verdict) + '">',
			esc(keyed(VERDICT_KEY, d.verdict, d.verdict)),
			'</span>',
		];
		if (kind) parts.push(span('agj-kind', kind));
		if (d.volunteer) parts.push(span('agj-kind', tw('judge.volunteer')));
		parts.push(span('agj-when', when(d.created_at)));
		return '<div class="agj-dhead">' + parts.join('') + '</div>';
	}

	function bodyHtml(d) {
		var why = d.reason || keyed(CODE_KEY, d.silence_code, '');
		var scored = d.score != null && d.threshold != null;
		var html = '';
		if (d.excerpt) html += line('agj-excerpt', d.excerpt);
		if (why) html += line('agj-why', why);
		if (scored) {
			html += line(
				'agj-score',
				tw('judge.score', { score: num(d.score), threshold: num(d.threshold) }),
			);
		}
		html += reactLine(d);
		// A silent or waiting decision may have no message at all; say so, the row can still be corrected.
		if (!d.message_ref && d.verdict !== 'speak') html += line('agj-sub', tw('judge.no_message'));
		return html;
	}

	function labeledHtml(d) {
		if (!d.label) return '';
		var text = esc(tw('judge.labeled', { label: tw(LABEL_KEY[d.label] || d.label) }));
		if (EFFECT_KEY[d.label_effect]) text += ' · ' + esc(tw(EFFECT_KEY[d.label_effect]));
		return '<div class="agj-labeled">' + text + '</div>';
	}

	function labelButton(id, label, pressed, busy, text) {
		var attrs =
			'type="button" class="ws-btn agj-btn" data-agj-label="' +
			label +
			'" data-agj-id="' +
			esc(id) +
			'"';
		if (pressed !== null) attrs += ' aria-pressed="' + (pressed ? 'true' : 'false') + '"';
		if (busy) attrs += ' disabled';
		return '<button ' + attrs + '>' + esc(text) + '</button>';
	}

	function actionsHtml(d, id, busy) {
		// The assistant was called by name: nothing to judge, so nothing to correct.
		if (d.address === 'certain') return line('agj-sub', tw('judge.direct_note'));
		var buttons = LABELS.map(function (label) {
			return labelButton(id, label, d.label === label, busy, tw(LABEL_KEY[label]));
		});
		if (d.label) buttons.push(labelButton(id, '', null, busy, tw('judge.label.clear')));
		return (
			'<div class="agj-actions" role="group" aria-label="' +
			esc(tw('judge.fix')) +
			'">' +
			buttons.join('') +
			'</div>'
		);
	}

	// One decision. `opts.busy`: the id being saved; `opts.note`: {id: text}, the outcome of the latest click (set only
	// once the server has answered).
	function decisionHtml(d, opts) {
		opts = opts || {};
		var id = String(d.decision_id);
		var busy = String(opts.busy || '') === id;
		var note = opts.note && opts.note[id];
		return (
			'<li class="agj-dec" data-agj-row="' +
			esc(id) +
			'">' +
			headHtml(d) +
			bodyHtml(d) +
			labeledHtml(d) +
			actionsHtml(d, id, busy) +
			(note ? '<div class="agj-note" role="status">' + esc(note) + '</div>' : '') +
			'</li>'
		);
	}

	function contextHtml(c, opts) {
		var decisions = c.decisions || [];
		var title = esc(ctxTitle(c));
		var sign = Number(c.offset) >= 0 ? '+' : '';
		var meta = tw('judge.threshold', { threshold: num(c.threshold), offset: sign + num(c.offset) });
		var list = decisions.length
			? '<ul class="agj-list">' +
				decisions
					.map(function (d) {
						return decisionHtml(d, opts);
					})
					.join('') +
				'</ul>'
			: line('agj-sub', tw('judge.empty'));
		return (
			'<section class="agj-ctx" aria-label="' +
			title +
			'"><div class="agj-ctx-head">' +
			title +
			'</div>' +
			line('agj-sub', meta) +
			list +
			'</section>'
		);
	}

	// The whole "judge" part (assistant card), or one context only (a team member row, `opts.compact`).
	function viewHtml(view, opts) {
		opts = opts || {};
		if (!view) return '';
		var contexts = view.contexts || [];
		var head = '';
		if (!opts.compact) {
			// The two explanatory lines live behind the "i" beside the title, keeping the Settings tab short.
			var learning = tw(view.resonance_on ? 'judge.learn_on' : 'judge.learn_off');
			head =
				'<div class="agj-head">' +
				esc(tw('judge.title')) +
				infoBtn() +
				'</div>' +
				infoBody(line('agj-sub', tw('judge.intro')) + line('agj-sub', learning));
		}
		var inner = contexts.length
			? contexts
					.map(function (c) {
						return contextHtml(c, opts);
					})
					.join('')
			: line('agj-sub', tw('judge.empty'));
		return '<div class="agj">' + head + inner + '</div>';
	}

	function agentBase(slug) {
		return '/agents/' + encodeURIComponent(slug) + '/judge';
	}

	function labelUrl(slug, brain) {
		return agentBase(slug) + '/label?brain=' + encodeURIComponent(brain || 'brain');
	}

	function viewUrl(slug, brain, ctx) {
		var url = agentBase(slug) + '?brain=' + encodeURIComponent(brain || 'brain');
		return ctx ? url + '&context_ref=' + encodeURIComponent(ctx) : url;
	}

	// Send a label. Resolves to {ok, decision, text}; `ok` only when the server answered 200.
	function postLabel(fetchFn, slug, brain, decisionId, label) {
		var failed = { ok: false, decision: null, text: tw('judge.save_failed') };
		var request = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ decision_id: Number(decisionId), label: label || '' }),
		};
		return fetchFn(labelUrl(slug, brain), request).then(
			function (response) {
				var body = response.json().catch(function () {
					return {};
				});
				return body.then(function (j) {
					if (response.status === 200 && j && j.ok) {
						return {
							ok: true,
							decision: j.decision || null,
							text: tw(label ? 'judge.saved' : 'judge.cleared'),
						};
					}
					return { ok: false, decision: null, text: (j && j.error) || failed.text };
				});
			},
			function () {
				return failed;
			},
		);
	}

	// ----- DOM side -----

	function brain() {
		try {
			var sessions = window.NaotaSessions;
			if (sessions && sessions.brain) return sessions.brain();
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (e) {
			return 'brain';
		}
	}

	var CACHE_MS = 15000;
	// "slug|ctx" -> {at, view}
	var views = {};
	// "slug|ctx" -> {busy, note}
	var clicks = {};

	function remember(key, view) {
		views[key] = { at: Date.now(), view: view };
	}

	function viewerFor(key) {
		return function () {
			return (views[key] || {}).view;
		};
	}

	function replaceDecision(view, fresh) {
		(view.contexts || []).forEach(function (c) {
			(c.decisions || []).forEach(function (d, i) {
				if (String(d.decision_id) === String(fresh.decision_id)) c.decisions[i] = fresh;
			});
		});
	}

	function paint(host, key, view, compact) {
		var progress = clicks[key] || {};
		host.innerHTML = viewHtml(view, { compact: compact, busy: progress.busy, note: progress.note });
	}

	// The judge view of one context, or null when the server did not give one; rejects on a network error.
	function fetchView(slug, ctx) {
		return window
			.fetch(viewUrl(slug, brain(), ctx), { credentials: 'same-origin' })
			.then(function (response) {
				return response.json().then(function (j) {
					var body = j || {};
					return response.status === 200 && body.judge ? body.judge : null;
				});
			});
	}

	// Reload one box after a label is saved (the server works out threshold and offset). On a network error the old
	// view stays.
	function refreshView(host, slug, key, compact) {
		if (!hasWindow() || !window.fetch) return null;
		var ctx = key.slice(key.indexOf('|') + 1);
		return fetchView(slug, ctx === '*' ? '' : ctx)
			.then(function (view) {
				if (!view) return;
				remember(key, view);
				paint(host, key, view, compact);
			})
			.catch(function () {
				return null;
			});
	}

	function bind(host, slug, key, getView, compact) {
		if (host.getAttribute('data-agj-bound') === '1') return;
		host.setAttribute('data-agj-bound', '1');
		host.addEventListener('click', function (e) {
			var button = e.target.closest ? e.target.closest('[data-agj-id]') : null;
			if (!button || !host.contains(button)) return;
			e.preventDefault();
			e.stopPropagation();
			var id = button.getAttribute('data-agj-id');
			var label = button.getAttribute('data-agj-label') || '';
			var progress = (clicks[key] = clicks[key] || { note: {} });
			if (progress.busy) return;
			progress.busy = id;
			progress.note[id] = tw('judge.saving');
			paint(host, key, getView(), compact);
			postLabel(window.fetch.bind(window), slug, brain(), id, label).then(function (result) {
				progress.busy = null;
				progress.note[id] = result.text;
				if (result.ok && result.decision) replaceDecision(getView(), result.decision);
				paint(host, key, getView(), compact);
				// A label moves the context's threshold on the server: fetch the view again so the "Threshold ...
				// (offset ...)" line shows the new numbers.
				if (result.ok) refreshView(host, slug, key, compact);
			});
		});
	}

	// Fill every `.agj-host[data-judge-slug]` inside `root` (the member rows that are open).
	function hydrate(root) {
		if (!root || !root.querySelectorAll) return;
		var hosts = root.querySelectorAll('.agj-host[data-judge-slug]');
		Array.prototype.forEach.call(hosts, function (host) {
			var slug = host.getAttribute('data-judge-slug');
			var ctx = host.getAttribute('data-judge-ctx') || '';
			var key = slug + '|' + ctx;
			var cached = views[key];
			bind(host, slug, key, viewerFor(key), true);
			if (cached && Date.now() - cached.at < CACHE_MS) {
				paint(host, key, cached.view, true);
				return;
			}
			var failed = line('agj-sub', tw('judge.load_failed'));
			host.innerHTML = line('agj-sub pg-loading', tw('judge.loading'));
			fetchView(slug, ctx)
				.then(function (view) {
					if (!view) {
						host.innerHTML = failed;
						return;
					}
					remember(key, view);
					paint(host, key, view, true);
				})
				.catch(function () {
					host.innerHTML = failed;
				});
		});
	}

	// Attach the correction buttons once the pulse page has put the HTML string into the DOM.
	function bindPulseHosts(slug, key) {
		var hosts = document.querySelectorAll('.agj-host.agj-pulse');
		Array.prototype.forEach.call(hosts, function (host) {
			if (host.getAttribute('data-judge-slug') === slug)
				bind(host, slug, key, viewerFor(key), false);
		});
	}

	// The "judge" part of the assistant card's pulse panel, called two ways. The pulse page (agent-pulse.js) calls
	// `render(view, null, {slug})` and needs an HTML STRING (the part sits at `view.parts.judge`); the older
	// `render(part, el, ctx)` draws straight into `el`.
	function render(a, el, ctx) {
		var slug = (ctx && ctx.slug) || '';
		var key = slug + '|*';
		if (el) {
			remember(key, a);
			paint(el, key, a, false);
			if (slug) bind(el, slug, key, viewerFor(key), false);
			return el.innerHTML;
		}
		// A team member row already has its own judge box for exactly that team (teams.js): not drawn twice.
		if (ctx && ctx.only) return '';
		var part = a && a.parts ? a.parts.judge : a;
		if (!part || part.error || !part.contexts) return '';
		remember(key, part);
		if (slug && typeof setTimeout === 'function' && typeof document !== 'undefined') {
			setTimeout(function () {
				bindPulseHosts(slug, key);
			}, 0);
		}
		return (
			'<div class="agj-host agj-pulse" data-judge-slug="' +
			esc(slug) +
			'" data-judge-ctx="">' +
			viewHtml(part, { compact: false }) +
			'</div>'
		);
	}

	var api = {
		decisionHtml: decisionHtml,
		contextHtml: contextHtml,
		viewHtml: viewHtml,
		postLabel: postLabel,
		labelUrl: labelUrl,
		viewUrl: viewUrl,
		hydrate: hydrate,
		render: render,
		refreshView: refreshView,
	};
	if (hasWindow()) {
		window.NaotaAgentJudge = api;
		window.NaotaPulseParts = window.NaotaPulseParts || [];
		window.NaotaPulseParts.push({ name: 'judge', render: render });
	}
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
