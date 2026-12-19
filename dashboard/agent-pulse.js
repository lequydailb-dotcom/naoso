/* agent-pulse.js: the proactive Pulse panel of one assistant (T3; design section 10, T3 contract
   section 4).

   Shown in two places:
   - the Partners page, right column of an assistant (workspace.js calls `mount`): every context,
     the private chat and each team;
   - a member row in the Teams drawer (teams.js calls `mount` with `only: "team:<id>"`): just that
     team's context.

   Reads GET /agents/{slug}/pulse. The Wake, Pause/Resume, Reset, Revert and fastest-pulse controls
   POST to /agents/{slug}/pulse/<action>. "Saved" is shown, and the panel redrawn, only AFTER the
   server answers 200; success is never shown early. Parts J (judging) and L (lessons) add their
   own sections through the `window.NaotaPulseParts` registry (an array of {name, render(view)}),
   so this file knows nothing about them.

   `renderPanel`, `labelForContext`, `describeChange` and `renderParts` are pure (no DOM, no network) so the
   tests run them under node. */
(function () {
	'use strict';

	// Checked on every call: a test may define `window` after this file was loaded.
	const hasWindow = () => typeof window !== 'undefined';

	// Translate through window.t in the page; under node read vi.json and fill {name} slots.
	function tw(key, vars) {
		if (hasWindow() && window.t) return window.t(key, vars);
		try {
			const text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, (slot, name) =>
				vars && vars[name] != null ? String(vars[name]) : slot,
			);
		} catch (e) {
			return key;
		}
	}

	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ESCAPES[ch]);

	// The "i" button (info-tip.js) hides the explanations behind a button by the title. Without it
	// (node tests) the explanations are drawn in place.
	const infoTip = () => (hasWindow() && window.NaotaInfo) || null;
	const infoBtn = () => (infoTip() ? infoTip().btn(tw('info.more')) : '');
	function infoBody(inner) {
		const tip = infoTip();
		return tip ? tip.body(inner) : `<div class="info-body">${inner}</div>`;
	}

	// Every key is written out WHOLE (never glued together) so the i18n checker can read each one.
	const TIER_KEY = [
		'pulse.tier_0',
		'pulse.tier_1',
		'pulse.tier_2',
		'pulse.tier_3',
		'pulse.tier_4',
		'pulse.tier_5',
		'pulse.tier_6',
		'pulse.tier_7',
		'pulse.tier_8',
	];
	const STATE_KEY = {
		active: 'pulse.state.active',
		awake: 'pulse.state.awake',
		slowed: 'pulse.state.slowed',
		hibernating: 'pulse.state.hibernating',
		waiting_owner: 'pulse.state.waiting_owner',
		off: 'pulse.state.off',
		paused: 'pulse.state.paused',
	};
	// Policy changes (observation window 6.4): kind names are shared with the Lessons part, the
	// statuses belong to the Pulse panel.
	const POLICY_KIND = {
		offset_set: 'lessons.change.offset_set',
		eagerness_set: 'lessons.change.eagerness_set',
		lesson_add: 'lessons.change.lesson_add',
		lesson_promote: 'lessons.change.lesson_promote',
		lesson_remove: 'lessons.change.lesson_remove',
	};
	const POLICY_STATUS = {
		observing: 'pulse.policy.status.observing',
		reverted: 'pulse.policy.status.reverted',
		kept: 'pulse.policy.status.kept',
	};
	const WHY_KEY = {
		direct_call: 'pulse.why.direct_call',
		owner_message: 'pulse.why.owner_message',
		owner_reply: 'pulse.why.owner_reply',
		new_job: 'pulse.why.new_job',
		reaction: 'pulse.why.reaction',
		manual: 'pulse.why.manual',
		related_event: 'pulse.why.related_event',
	};
	const REASON_KEY = {
		helpful: 'pulse.reason.helpful',
		unhelpful: 'pulse.reason.unhelpful',
		low_demand: 'pulse.reason.low_demand',
		wake: 'pulse.reason.wake',
		max_tier: 'pulse.reason.max_tier',
	};
	const EV_KEY = {
		tier_change: 'pulse.ev.tier_change',
		revert: 'pulse.ev.revert',
		reset: 'pulse.ev.reset',
		max_tier: 'pulse.ev.max_tier',
		on: 'pulse.ev.on',
		off: 'pulse.ev.off',
		paused: 'pulse.ev.paused',
		resume: 'pulse.ev.resume',
		policy_change: 'pulse.ev.policy_change',
		policy_revert: 'pulse.ev.policy_revert',
	};
	const FB_KIND_KEY = {
		reaction: 'pulse.fb.kind.reaction',
		reaction_reason: 'pulse.fb.kind.reaction_reason',
		host_event: 'pulse.fb.kind.host_event',
		seen_ignored: 'pulse.fb.kind.seen_ignored',
	};
	const FB_STATUS_KEY = {
		live: 'pulse.fb.status.live',
		void: 'pulse.fb.status.void',
		superseded: 'pulse.fb.status.superseded',
	};
	const PROP_STATUS_KEY = {
		pending: 'pulse.prop.status.pending',
		rejected: 'pulse.prop.status.rejected',
		accepted: 'pulse.prop.status.accepted',
	};
	// Labels for a change source that is not a wake reason.
	const SOURCE_KEY = {
		owner: 'pulse.by_owner',
		schedule: 'pulse.by_schedule',
		auto: 'pulse.by_auto',
	};

	const LIST_LIMIT = 8;
	const SEP = ' · ';

	// Own keys only, so "constructor" and friends never count as a known value.
	const pick = (table, value, fallback) =>
		Object.prototype.hasOwnProperty.call(table, value) ? table[value] : fallback;

	// Rows meant for this context: everything when no `only` is set.
	const forContext = (rows, only, alsoShared) =>
		(rows || []).filter(
			(row) => !only || row.context_ref === only || (alsoShared && row.context_ref === '*'),
		);

	const disabledIf = (flag) => (flag ? ' disabled' : '');

	// One action button; `data` is the extra attribute text (leading space included).
	const actButton = (action, data, extra, label) =>
		`<button type="button" class="ws-btn pulse-act" data-pulse-act="${action}"${data}${extra}>` +
		`${esc(label)}</button>`;

	// A titled section of list items; nothing at all when there are no items.
	function section(titleKey, listClass, items, drawItem) {
		if (items.length === 0) return '';
		const body = items.slice(0, LIST_LIMIT).map(drawItem).join('');
		return (
			`<div class="pulse-sub">${esc(tw(titleKey))}</div>` + `<ul class="${listClass}">${body}</ul>`
		);
	}

	function labelForTier(tier) {
		const level = Number(tier);
		if (!(level >= 0 && level <= 8)) return '';
		return tw(TIER_KEY[level]);
	}

	const labelForState = (state) => tw(pick(STATE_KEY, state, 'pulse.state.awake'));

	function labelForContext(ctx, teamNames) {
		const ref = String(ctx || '');
		if (ref === '*') return tw('pulse.ctx_all');
		if (ref.startsWith('dm:')) return tw('pulse.ctx_dm');
		if (!ref.startsWith('team:')) return ref;
		const teamId = ref.slice('team:'.length);
		const names = teamNames || {};
		return tw('pulse.ctx_team', { name: names[teamId] || teamId });
	}

	function formatWhen(ts) {
		if (ts === null || ts === undefined) return tw('pulse.never');
		try {
			return new Date(Number(ts) * 1000).toLocaleString();
		} catch (e) {
			return String(ts);
		}
	}

	function num(value, digits) {
		const scale = Math.pow(10, digits);
		return (Math.round(Number(value || 0) * scale) / scale).toFixed(digits);
	}

	const wakeWhy = (why) => (pick(WHY_KEY, why, '') ? tw(WHY_KEY[why]) : why);

	function sourceLabel(source) {
		if (pick(WHY_KEY, source, '')) return tw(WHY_KEY[source]);
		const key = pick(SOURCE_KEY, source, '');
		return key ? tw(key) : source;
	}

	/* One pulse change: its kind, before and after, the reason and who made it. */
	function describeChange(ev) {
		const event = ev || {};
		const pieces = [tw(pick(EV_KEY, event.kind, 'pulse.ev.tier_change'))];
		if (['tier_change', 'revert', 'reset'].includes(event.kind)) {
			const from = (event.before || {}).tier;
			const to = (event.after || {}).tier;
			if (from != null && to != null) {
				pieces.push(
					tw('pulse.change_line', { before: labelForTier(from), after: labelForTier(to) }),
				);
			}
		}
		if (event.reason && pick(REASON_KEY, event.reason, ''))
			pieces.push(tw(REASON_KEY[event.reason]));
		if (event.source) pieces.push(tw('pulse.source', { s: sourceLabel(event.source) }));
		return pieces.join(SEP);
	}

	function emojiOf(value) {
		let reactions = (hasWindow() && window.NaotaReactions) || null;
		if (!reactions) {
			try {
				reactions = require('./reactions.js');
			} catch (e) {
				reactions = null;
			}
		}
		const found = reactions && reactions.emojiOf ? reactions.emojiOf(value) : null;
		return found ? found.emoji || '' : '';
	}

	function describeFeedback(f) {
		const item = f || {};
		const isReaction = item.kind === 'reaction' || item.kind === 'reaction_reason';
		const mark = isReaction ? emojiOf(item.emoji) : '';
		const share = Number(item.share);
		const shareText =
			share < 0.999 ? ' ' + tw('pulse.fb.share', { p: Math.round(share * 100) }) : '';
		const kind = tw(pick(FB_KIND_KEY, item.kind, 'pulse.fb.kind.host_event'));
		const status = tw(pick(FB_STATUS_KEY, item.status, 'pulse.fb.status.live'));
		return (
			(mark ? `${mark} ` : '') +
			kind +
			shareText +
			SEP +
			labelForContext(item.context_ref) +
			SEP +
			status
		);
	}

	/* A proposal from the scan: while pending it offers Accept as a task / Reject, then only the
	   status. */
	function proposalItem(p, o) {
		const busy = disabledIf(o.busy && o.busy['pp' + p.id]);
		const pid = ` data-pid="${esc(p.id)}"`;
		let controls = '';
		if (p.status === 'pending') {
			controls =
				'<div class="pulse-acts">' +
				actButton('proposal_accept', pid, busy, tw('pulse.btn.accept')) +
				actButton('proposal_reject', pid, busy, tw('pulse.btn.reject')) +
				'</div>';
		}
		const brief = p.brief ? SEP + esc(p.brief) : '';
		const status = tw(pick(PROP_STATUS_KEY, p.status, 'pulse.prop.status.pending'));
		return (
			`<li><strong>${esc(p.title)}</strong>${brief}${SEP}` +
			esc(labelForContext(p.context_ref, o.teamNames)) +
			SEP +
			esc(status) +
			controls +
			'</li>'
		);
	}

	function renderProposals(list, o) {
		const items = forContext(list, o.only, false);
		return section('pulse.proposals_title', 'pulse-list', items, (p) => proposalItem(p, o));
	}

	function renderContextRow(c, o) {
		const ctx = c.context_ref;
		const paused = c.state === 'paused';
		const shownTier = c.state === 'hibernating' ? labelForTier(8) : labelForTier(c.tier);
		const nextReview =
			c.next_due_at == null ? tw('pulse.none_scheduled') : formatWhen(c.next_due_at);
		const facts = [
			tw('pulse.state_tier', { s: labelForState(c.state), t: shownTier }),
			tw('pulse.last_review', { t: formatWhen(c.last_eval_at) }),
			tw('pulse.next_review', { t: nextReview }),
		];
		if (c.last_wake_why) facts.push(tw('pulse.wake_reason', { r: wakeWhy(c.last_wake_why) }));
		facts.push(tw('pulse.usefulness', { u: num(c.u, 2), c: num(c.confidence, 2) }));

		const locked = disabledIf((o.busy && o.busy[ctx]) || c.state === 'off');
		const ctxAttr = ` data-ctx="${esc(ctx)}"`;
		const controls =
			'<div class="pulse-acts">' +
			actButton('wake', ctxAttr, paused ? ' disabled' : locked, tw('pulse.btn.wake')) +
			actButton(
				paused ? 'resume' : 'pause',
				ctxAttr,
				locked,
				tw(paused ? 'pulse.btn.resume' : 'pulse.btn.pause'),
			) +
			actButton('reset', ctxAttr, locked, tw('pulse.btn.reset')) +
			'</div>';
		const badge = c.quota_wait ? `<span class="pulse-badge">${esc(tw('pulse.quota'))}</span>` : '';
		const name = esc(labelForContext(ctx, o.teamNames));
		const rows = facts.map((fact) => `<div class="pulse-line">${esc(fact)}</div>`).join('');
		return (
			`<div class="pulse-ctx"${ctxAttr}><div class="pulse-ctx-head">` +
			`<span class="pulse-ctx-name">${name}</span>${badge}</div>` +
			rows +
			controls +
			'</div>'
		);
	}

	/* Policy changes still under observation (6.4): the owner can revert one with a button (T3
	   review P3). */
	function renderPolicyChanges(list, o) {
		const items = forContext(list, o.only, true);
		return section('pulse.policy_title', 'pulse-list', items, (p) => {
			const kind = tw(POLICY_KIND[p.kind] || 'pulse.policy.kind_other');
			const status = tw(POLICY_STATUS[p.status] || 'pulse.policy.status.observing');
			let revert = '';
			if (p.status === 'observing') {
				const busy = disabledIf(o.busy && o.busy['pc' + p.id]);
				const attr = ` data-change="${esc(p.id)}"`;
				revert = ' ' + actButton('revert_policy', attr, busy, tw('pulse.btn.revert'));
			}
			const where = esc(labelForContext(p.context_ref, o.teamNames));
			return `<li>${esc(kind)}${SEP}${where}${SEP}${esc(status)}${revert}</li>`;
		});
	}

	/* 2026-11-14 (full Auto): the times the assistant booked itself to check back, with what it
	   will check. Shown on the full panel and the compact column, so the owner sees it coming. */
	function renderFollowups(list, o) {
		const items = forContext(list, o.only, false);
		return section('pulse.followups_title', 'pulse-list pulse-followups', items, (f) => {
			const line = tw('pulse.followup_line', { t: formatWhen(f.due_at), note: f.note || '' });
			return `<li>${esc(line)}</li>`;
		});
	}

	const registeredParts = (registry) =>
		registry || (hasWindow() ? window.NaotaPulseParts : null) || [];

	/* Sections of parts J and L (the registry). Each escapes its own text; one that throws only
	   loses its own section. */
	function renderParts(view, registry, ctx) {
		return registeredParts(registry)
			.map((part) => {
				try {
					// render(view, null, {slug}): parts that need the slug (the judge's edit button,
					// a lesson's withdraw button) read it from the context.
					const canRender = part && typeof part.render === 'function';
					const inner = canRender ? part.render(view || {}, null, ctx || {}) : '';
					if (!inner) return '';
					return `<div class="pulse-part" data-part="${esc(part.name || '')}">${inner}</div>`;
				} catch (e) {
					return '';
				}
			})
			.join('');
	}

	const noteLines = (texts) =>
		texts
			.filter(Boolean)
			.map((text) => `<div class="pulse-line pulse-note">${esc(text)}</div>`)
			.join('');

	function statusLine(o) {
		if (o.err) {
			const text = tw('pulse.error', { e: o.err });
			return `<div class="pulse-line pulse-err" role="alert">${esc(text)}</div>`;
		}
		if (o.msg) return `<div class="pulse-line pulse-ok" role="status">${esc(o.msg)}</div>`;
		return '';
	}

	function maxTierPicker(view) {
		const current = view.aggregate ? Number(view.aggregate.max_tier) : 1;
		let options = '';
		for (let level = 0; level <= 7; level++) {
			const selected = level === current ? ' selected' : '';
			options += `<option value="${level}"${selected}>${esc(labelForTier(level))}</option>`;
		}
		return (
			`<label class="pulse-max"><span>${esc(tw('pulse.max_tier'))}</span>` +
			`<select class="pulse-max-sel">${options}</select></label>`
		);
	}

	function changesHtml(list, o) {
		const items = forContext(list, o.only, true);
		return section('pulse.changes_title', 'pulse-list', items, (e) => {
			let revert = '';
			if (e.kind === 'tier_change' && !e.reverted_by) {
				const attr = ` data-ev="${esc(e.id)}"`;
				revert = ' ' + actButton('revert', attr, '', tw('pulse.btn.revert'));
			}
			const where = esc(labelForContext(e.context_ref, o.teamNames));
			return `<li>${esc(describeChange(e))}${SEP}${where}${revert}</li>`;
		});
	}

	/* The whole panel. `view`: the GET /agents/{slug}/pulse answer. `opts`: {only, teamNames, busy,
	   msg, err, registry}. */
	function renderPanel(view, opts) {
		const o = opts || {};
		const v = view || {};
		const head =
			`<div class="pulse-head"><span class="pulse-title">${esc(tw('pulse.title'))}` +
			`${infoBtn()}</span></div>`;
		// The Settings tab stays short: every explanation sits behind the "i" next to the title,
		// right after it, and only the pulse rows and the picker show. Empty lines are dropped.
		const wholeAgent = !o.only;
		const resonanceKey = v.resonance ? 'pulse.resonance_on' : 'pulse.resonance_off';
		const explained = infoBody(
			noteLines([
				tw(resonanceKey),
				wholeAgent ? tw('pulse.intro') : '',
				wholeAgent && v.agent_key ? tw('pulse.max_tier_note') : '',
			]),
		);
		const contexts = forContext(v.contexts, o.only, false);
		let rows;
		if (!v.agent_key || contexts.length === 0) {
			// Auto is on but no pulse row exists yet (before the first wake): say exactly that,
			// rather than advising to switch Auto on.
			rows = `<div class="pulse-line">${esc(tw(v.resonance ? 'pulse.empty_waiting' : 'pulse.empty'))}</div>`;
		} else {
			rows = contexts.map((c) => renderContextRow(c, o)).join('');
		}
		const picker = wholeAgent && v.agent_key ? maxTierPicker(v) : '';
		const feedback = section(
			'pulse.feedback_title',
			'pulse-list',
			forContext(v.feedback, o.only, false),
			(f) => `<li>${esc(describeFeedback(f))}</li>`,
		);
		// A team member row (`only`): parts draw just that context, with team names instead of ids.
		const partContext = {
			slug: o.slug || v.slug || '',
			only: o.only || '',
			teamNames: o.teamNames || {},
		};
		return [
			head,
			explained,
			rows,
			picker,
			changesHtml(v.changes, o),
			renderPolicyChanges(v.policy_changes, o),
			feedback,
			renderProposals(v.proposals, o),
			renderFollowups(v.followups, o),
			renderParts(v, o.registry, partContext),
			statusLine(o),
		].join('');
	}

	/* The compact panel for an assistant's Settings column: no pulse rows, thresholds or change
	   history. Only the plain-words quota lines (registry parts with `compact(view)`) and the
	   proposals still waiting for the owner, if any. The full panel stays in the Teams member row. */
	function renderCompact(view, opts) {
		const o = opts || {};
		const v = view || {};
		const quotas = registeredParts(o.registry)
			.map((part) => {
				try {
					return part && typeof part.compact === 'function' ? part.compact(v) : '';
				} catch (e) {
					return '';
				}
			})
			.join('');
		const waiting = (v.proposals || []).filter((p) => p.status === 'pending');
		return quotas + renderProposals(waiting, o) + renderFollowups(v.followups, o) + statusLine(o);
	}

	/* Resolves to {code, j}; the caller treats only a 200 with ok === true as success. */
	function call(url, body) {
		const init =
			body === undefined
				? { credentials: 'same-origin' }
				: {
						credentials: 'same-origin',
						method: 'POST',
						headers: { 'Content-Type': 'application/json' },
						body: JSON.stringify(body || {}),
					};
		return fetch(url, init).then((response) =>
			response.json().then(
				(j) => ({ code: response.status, j }),
				() => ({ code: response.status, j: {} }),
			),
		);
	}

	function currentBrain(o) {
		const chosen = o && o.brain;
		if (chosen) return chosen;
		try {
			return (window.NaotaSessions && window.NaotaSessions.brain()) || 'brain';
		} catch (e) {
			return 'brain';
		}
	}

	const succeeded = (res) => res.code === 200 && res.j && res.j.ok === true;
	const errorText = (e) => (e && e.error) || tw('pulse.error_generic');

	/* Attach the panel to `host` and return {reload}. An action reports success only after the
	   server answered 200. */
	function mount(host, opts) {
		if (!(host && opts && opts.slug)) return null;
		const o = Object.assign({ busy: {} }, opts);
		let view = null;
		const base = `/agents/${encodeURIComponent(o.slug)}/pulse`;
		const brainQuery = () => '?brain=' + encodeURIComponent(currentBrain(o));

		function draw() {
			host.classList.add('pulse-panel');
			host.innerHTML = o.compact ? renderCompact(view, o) : renderPanel(view, o);
		}

		const load = () =>
			call(base + brainQuery())
				.then((res) => {
					if (!succeeded(res)) throw res.j;
					view = res.j;
					o.err = '';
					draw();
				})
				.catch((e) => {
					o.err = errorText(e);
					draw();
				});

		function act(action, body, busyKey) {
			o.busy[busyKey] = true;
			o.msg = '';
			o.err = '';
			draw();
			return call(`${base}/${action}${brainQuery()}`, body || {})
				.then((res) => {
					if (!succeeded(res)) throw res.j;
					view = res.j.view || view;
					o.msg = tw('pulse.done');
				})
				.catch((e) => {
					o.err = errorText(e);
				})
				.then(() => {
					o.busy[busyKey] = false;
					draw();
				});
		}

		function onButton(button) {
			const action = button.getAttribute('data-pulse-act');
			if (action === 'revert') {
				const eventId = button.getAttribute('data-ev');
				return act('revert', { event_id: Number(eventId) }, 'ev' + eventId);
			}
			if (action === 'revert_policy') {
				const changeId = button.getAttribute('data-change');
				return act('revert', { change_id: Number(changeId) }, 'pc' + changeId);
			}
			if (action === 'proposal_accept' || action === 'proposal_reject') {
				const pid = button.getAttribute('data-pid');
				const verdict = action === 'proposal_accept' ? 'accept' : 'reject';
				return act(`proposals/${encodeURIComponent(pid)}/${verdict}`, {}, 'pp' + pid);
			}
			const ctx = button.getAttribute('data-ctx');
			act(action, { context_ref: ctx }, ctx);
		}

		host.addEventListener('click', (ev) => {
			const target = ev.target;
			const button = target && target.closest ? target.closest('[data-pulse-act]') : null;
			if (button && !button.disabled && host.contains(button)) onButton(button);
		});
		host.addEventListener('change', (ev) => {
			const target = ev.target;
			if (target && target.classList && target.classList.contains('pulse-max-sel')) {
				act('max_tier', { tier: Number(target.value) }, 'max');
			}
		});
		// Team names for the context labels (read only). On failure the labels show team ids.
		function fetchTeamNames() {
			const names = {};
			o.teamNames = names;
			call('/teams' + brainQuery())
				.then((res) => {
					for (const team of (res.j && res.j.teams) || []) names[team.team_id] = team.name || '';
					if (view !== null) draw();
				})
				.catch(() => {});
		}
		if (!o.teamNames) fetchTeamNames();
		const handle = { reload: load };
		load();
		return handle;
	}

	if (hasWindow() && !window.NaotaPulseParts) window.NaotaPulseParts = [];
	const api = {
		panelHtml: renderPanel,
		contextLabel: labelForContext,
		changeLine: describeChange,
		feedbackLine: describeFeedback,
		partsHtml: renderParts,
		followupsHtml: renderFollowups,
		compactHtml: renderCompact,
		proposalsHtml: renderProposals,
		policyHtml: renderPolicyChanges,
		tierLabel: labelForTier,
		stateLabel: labelForState,
		mount,
	};
	if (hasWindow()) window.NaotaPulse = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
