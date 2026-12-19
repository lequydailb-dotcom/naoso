/* Owner-only review of one skill edit, byte for byte. Anything the server returns is shown as
   plain text: it is never parsed as HTML or Markdown. */
(function () {
	'use strict';
	// Only one panel exists at a time; the serial makes every panel's version unique.
	let openPanel = null;
	let panelSerial = 0;
	const utf8 = new TextEncoder();
	const SHA256_HEX = /^[a-f0-9]{64}$/;
	const MAX_EXACT_BYTES = 1048576;
	const REQUEST_TIMEOUT_MS = 30000;
	const POLL_MS = 5000;
	const HIGH_SURROGATE = /[\uD800-\uDBFF]/;
	const LOW_SURROGATE = /[\uDC00-\uDFFF]/;
	const STATUS_KEYS = new Map([
		[409, 'stale'],
		[400, 'rejected'],
	]);
	const REASONING_FIELDS = [
		'hypothesis',
		'failure_signature',
		'expected_behavior',
		'possible_regressions',
	];
	const SURFACES = ['dm', 'team', 'kanban', 'workflow'];
	const SHARE_CHOICES = [100, 10, 25, 50];
	const FIXTURE_FACTS = [
		'source_ref',
		'source_version',
		'timezone',
		'data_period',
		'cutoff',
		'schema',
	];
	const FOCUSABLE = "button, input, textarea, select, a[href], [tabindex='0']";

	const tr = (key) => t('improve.' + (key ?? ''));
	const at = (prefix, id, suffix = '') => prefix + encodeURIComponent(id) + suffix;
	const forTarget = (base, s) => base + '?target_id=' + encodeURIComponent(s.context.target_id);
	// Fill "{x}" placeholders one at a time, first occurrence only, like the translations expect.
	const fill = (text, pairs) =>
		pairs.reduce((out, [mark, value]) => out.replace(mark, value), text);
	const when = (seconds, how) => new Date(seconds * 1000)[how]();

	// ---- small DOM helpers ---------------------------------------------------------------------

	function el(tag, text, action) {
		const made = document.createElement(tag);
		if (text != null) made.textContent = String(text);
		if (action) made.setAttribute('data-action', action);
		return made;
	}
	function control(label, action, onClick) {
		const made = el('button', label, action);
		made.type = 'button';
		made.onclick = onClick;
		return made;
	}
	function explain(parent, text) {
		const toggle = control(tr('explanation'), 'explanation', null);
		toggle.className = 'info-i with-text';
		toggle.setAttribute('aria-expanded', 'false');
		const detail = el('div', text);
		detail.className = 'info-body';
		detail.hidden = true;
		// No handler here: info-tip.js opens and closes every .info-i through one delegated listener.
		parent.append(toggle, detail);
	}
	function section(action, titleKey, hintKey) {
		const box = el('div', null, action);
		box.append(el('h3', tr(titleKey)));
		explain(box, tr(hintKey));
		return box;
	}
	function field(parent, key, kind = 'textarea') {
		const label = el('label', tr(key));
		const input = el(kind, null, key);
		if (kind === 'input') input.type = 'number';
		label.append(input);
		parent.append(label);
		return input;
	}
	function picker(parent, labelKey, action) {
		const label = el('label', tr(labelKey));
		const select = el('select', null, action);
		label.append(select);
		parent.append(label);
		return select;
	}
	function tickbox(parent, labelKey, action) {
		const label = el('label', tr(labelKey));
		const box = el('input', null, action);
		box.type = 'checkbox';
		label.prepend(box);
		parent.append(label);
		return box;
	}
	function addAgents(select, agents, described) {
		for (const agent of agents) {
			const shown = agent.name || agent.slug;
			const option = el('option', shown);
			option.value = agent.slug;
			if (described) {
				if (agent.description) option.setAttribute('data-desc', agent.description);
				option.setAttribute('data-name', shown);
			}
			select.append(option);
		}
	}
	function contextTitle(row) {
		const goals = row.objectives.map((x) => x.objective).join(' · ');
		return (goals || tr('prepared_context')) + ' · ' + when(row.created_at, 'toLocaleDateString');
	}

	// ---- panel lifetime ------------------------------------------------------------------------

	function live(s, version = s.version) {
		if (openPanel !== s || s.version !== version) return false;
		if (s.isCurrent && !s.isCurrent()) return false;
		return !window.currentBrainPath || window.currentBrainPath() === s.brain;
	}
	function reset(s) {
		s.version++;
		if (s.experiments) {
			s.experiments.dispose();
			s.experiments = null;
		}
		for (const pending of s.requests) pending.abort();
		s.requests.clear();
		for (const area of [s.review, s.form, s.applied]) area?.replaceChildren();
	}
	function dispose() {
		if (!openPanel) return;
		const s = openPanel;
		reset(s);
		clearInterval(s.watch);
		s.panel.remove();
		openPanel = null;
		panelSerial++;
	}
	function report(s, error) {
		if (live(s)) s.status.textContent = tr(STATUS_KEYS.get(error.status) || 'unavailable');
	}
	function say(s, key) {
		s.status.textContent = tr(key);
	}
	// Click handler that turns any failure into the panel's status line.
	const guarded = (s, work) => async () => {
		try {
			await work();
		} catch (error) {
			report(s, error);
		}
	};

	// ---- server calls --------------------------------------------------------------------------

	async function call(s, path, body) {
		if (!live(s)) throw Error('stale_panel');
		const version = s.version;
		const url = path + (path.includes('?') ? '&' : '?') + 'brain=' + encodeURIComponent(s.brain);
		const aborter = new AbortController();
		const timer = setTimeout(() => aborter.abort(), REQUEST_TIMEOUT_MS);
		s.requests.add(aborter);
		try {
			const init = { credentials: 'same-origin', signal: aborter.signal };
			if (body !== undefined) {
				init.method = 'POST';
				init.headers = { 'Content-Type': 'application/json' };
				init.body = JSON.stringify(body);
			}
			const response = await fetch(url, init);
			const value = await response.json();
			// The panel may have moved on while the answer travelled; never render a stale one.
			if (!live(s, version)) throw Error('stale_panel');
			if (!response.ok || value.ok !== true) {
				const refused = Error('request_unavailable');
				refused.status = response.status;
				throw refused;
			}
			return value;
		} finally {
			clearTimeout(timer);
			s.requests.delete(aborter);
		}
	}
	function eventKey(s, operation, payload) {
		// One intent, one key: a retry after an unknown network outcome replays instead of repeating.
		const intent = operation + JSON.stringify(payload);
		if (!s.events.has(intent)) s.events.set(intent, 'candidate-ui-' + crypto.randomUUID());
		return s.events.get(intent);
	}
	async function post(s, path, payload, operation) {
		const intent = operation + JSON.stringify(payload);
		const key = eventKey(s, operation, payload);
		const value = await call(s, path, { ...payload, event_key: key });
		// Acknowledged means done, so the next click is a fresh intent. A request whose outcome
		// never arrived keeps its key for an exact retry.
		if (s.events.get(intent) === key) s.events.delete(intent);
		return value;
	}
	async function verified(value) {
		if (!value || typeof value.text !== 'string' || !SHA256_HEX.test(value.hash)) {
			throw Error('exact_text_required');
		}
		const bytes = utf8.encode(value.text);
		if (bytes.length !== value.byte_size || bytes.length > MAX_EXACT_BYTES) {
			throw Error('exact_size_changed');
		}
		const sum = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
		const hex = Array.from(sum, (b) => b.toString(16).padStart(2, '0')).join('');
		if (hex !== value.hash) throw Error('exact_hash_changed');
		return bytes;
	}
	function showExact(s, parent, heading, value, bytes, action) {
		const version = s.version;
		const facts = `${value.byte_size} ${tr('bytes')} · SHA-256 ${value.hash}`;
		parent.append(el('h4', heading), el('p', facts, action + '-facts'));
		const text = el('pre', value.text, action + '-text');
		text.tabIndex = 0;
		parent.append(text);
		const save = () => {
			if (!live(s, version)) return;
			const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }));
			const link = el('a');
			link.href = url;
			link.download = action + '.txt';
			link.click();
			setTimeout(() => URL.revokeObjectURL(url), 1000);
		};
		parent.append(control(tr('download'), action + '-download', save));
	}
	function contextOpen(s) {
		const ctx = s.context;
		return ctx && ctx.grant_status === 'active' && ctx.base_generation === ctx.current_generation;
	}
	const authorityKey = (authority) =>
		authority.status === 'active' ? 'edit_authorized' : 'edit_revoked';

	// ---- candidate list and the "applied" column ----------------------------------------------

	async function listCandidates(s) {
		const path =
			'/improvement-candidates?experiment_id=' + encodeURIComponent(s.context.experiment_id);
		const data = await call(s, path);
		if (!Array.isArray(data.candidates)) throw Error('candidate_metadata_required');
		s.rows = data.candidates;
		s.list.replaceChildren();
		for (const row of s.rows) {
			const card = el('div');
			card.append(el('p', `${tr('proposal')} ${row.ordinal} · ${tr('semantic_pending')}`));
			if (row.edit_authority) card.append(el('p', tr(authorityKey(row.edit_authority))));
			const open = () => openReview(s, row.candidate_id);
			card.append(control(tr('review'), 'review-' + row.candidate_id, open));
			s.list.append(card);
		}
		if (!s.rows.length) s.list.append(el('p', tr('no_candidates')));
		await refreshApplied(s);
		return s.rows;
	}
	// M2E: activations point one assistant's chat at a candidate. Every label comes from server state.
	async function refreshApplied(s) {
		const version = s.version;
		const data = await call(s, forTarget('/improvement-activations', s));
		if (!live(s, version) || !Array.isArray(data.activations)) return;
		s.applied.replaceChildren(el('h3', tr('activations_title')));
		for (const row of data.activations) s.applied.append(activationCard(s, row, version));
		if (!data.activations.length) s.applied.append(el('p', tr('no_activations')));
		await autoScopes(s, version);
		await routingSection(s, version);
		await procedureSection(s, version);
		await governanceSection(s, version);
	}
	function activationCard(s, row, version) {
		const card = el('div', null, 'activation-' + row.activation_id);
		const selector = row.selector;
		const who = (selector && (selector.agent_slug || selector.agent_key)) || '';
		card.append(el('p', `${who} · ${tr('state_' + row.state)}`));
		card.append(el('p', tr(row.evidence_level === 'qualified' ? 'qualified' : 'manual_trial')));
		if (row.state === 'suspended') card.append(el('p', tr('reason_' + row.reason)));
		const trial = row.canary;
		if (trial) {
			card.append(
				el('p', `${tr('canary')} ${trial.allocation_pct}% · ${tr('canary_state_' + trial.state)}`),
			);
			if (trial.state === 'canary') {
				const look = () => showCanary(s, row, card);
				card.append(control(tr('canary_open'), 'canary-' + row.activation_id, look));
			}
		}
		if (row.state !== 'active') return card;
		const undo = control(tr('revert'), 'revert-' + row.activation_id, async () => {
			if (!live(s, version) || undo.disabled) return;
			undo.disabled = true;
			try {
				const body = { expected_generation: row.generation };
				const path = at('/improvement-activations/', row.activation_id, '/revert');
				await post(s, path, body, 'revert-' + row.activation_id);
				say(s, 'reverted_ok');
				await refreshApplied(s);
			} catch (error) {
				report(s, error);
				undo.disabled = false;
			}
		});
		card.append(undo);
		return card;
	}
	// M8: one switch that pauses every live improvement of the brain (skill fixes, procedures,
	// descriptions and bundles alike).
	async function governanceSection(s, version) {
		const data = await call(s, '/improvement-governance');
		if (!live(s, version)) return;
		const running = data.live || [];
		const box = section('governance', 'governance_title', 'governance_hint');
		const count = fill(tr('governance_live'), [['{n}', String(running.length)]]);
		box.append(el('p', count, 'governance-count'));
		const pause = control(tr('governance_pause'), 'governance-pause', async () => {
			if (!live(s, version) || pause.disabled || !running.length) return;
			pause.disabled = true;
			try {
				const operation = 'governance-pause-' + running.length;
				const result = await post(s, '/improvement-governance/suspend-all', {}, operation);
				const someLeft = result.remaining && result.remaining.length;
				say(s, someLeft ? 'governance_partial' : 'governance_done');
				await refreshApplied(s);
			} catch (error) {
				report(s, error);
				pause.disabled = false;
			}
		});
		pause.disabled = !running.length;
		box.append(pause);
		s.applied.append(box);
	}
	// One routing case per line: kind | expected skill | question. Only the first two bars split, so
	// the question may contain "|" itself.
	function parseCases(text) {
		const cases = [];
		for (const line of text.split(/\r?\n/)) {
			const parts = line.split('|');
			if (parts.length < 3) continue;
			const [kind, expected, ...rest] = parts;
			const query = rest.join('|').trim();
			if (!query) continue;
			const negative = kind.trim() === 'negative';
			cases.push({ kind: kind.trim(), expected: negative ? '' : expected.trim(), query });
		}
		return cases;
	}
	// M4: a new skill description is scored on intent cases by Naota's own router, then may be
	// applied to the brain's main chat (API engines only).
	async function routingSection(s, version) {
		const data = await call(s, forTarget('/improvement-routing', s));
		if (!live(s, version)) return;
		const box = section('routing', 'routing_title', 'routing_hint');
		for (const overlay of (data.overlays || []).filter((x) => x.state === 'active')) {
			const line = el('div', null, 'routing-overlay-' + overlay.overlay_id);
			line.append(el('p', tr('routing_active') + ': ' + overlay.description));
			const undo = guarded(s, async () => {
				const path = at('/improvement-routing-overlays/', overlay.overlay_id, '/revert');
				const body = { expected_generation: overlay.generation };
				await post(s, path, body, 'routing-revert-' + overlay.overlay_id);
				await refreshApplied(s);
			});
			line.append(control(tr('revert'), 'routing-revert-' + overlay.overlay_id, undo));
			box.append(line);
		}
		const description = field(box, 'routing_description');
		description.rows = 2;
		const cases = field(box, 'routing_cases');
		cases.rows = 6;
		const outcome = el('div', null, 'routing-result');
		const evaluate = async () => {
			if (!live(s, version)) return;
			try {
				const body = {
					target_id: s.context.target_id,
					description: description.value,
					cases: parseCases(cases.value),
				};
				const scored = (await post(s, '/improvement-routing/evaluate', body, 'routing-evaluate'))
					.routing;
				const tally = scored.report.outcomes;
				outcome.replaceChildren(
					el('p', `${tr('routing_verdict')}: ${tr('routing_verdict_' + scored.verdict)}`),
					el(
						'p',
						`${tr('routing_wins')}: ${tally.win} · ${tr('routing_losses')}: ${tally.loss} · ${tr('routing_ties')}: ${tally.tie}`,
					),
					el('p', tr('routing_cli_not_measured')),
				);
				if (scored.verdict === 'rejected') return;
				const adopt = guarded(s, async () => {
					const path = at('/improvement-routing/', scored.candidate_id, '/apply');
					await post(s, path, {}, 'routing-apply-' + scored.candidate_id);
					await refreshApplied(s);
				});
				outcome.append(control(tr('routing_apply'), 'routing-apply', adopt));
			} catch (error) {
				report(s, error);
			}
		};
		box.append(control(tr('routing_evaluate'), 'routing-evaluate', evaluate));
		box.append(outcome);
		s.applied.append(box);
	}

	// ---- assistant procedures (M5) and bundles (M6) -------------------------------------------

	function draftLine(action, heading, text, useAction, editor) {
		const line = el('div', null, action);
		line.append(el('p', heading), el('pre', text));
		const use = () => {
			editor.value = text;
		};
		line.append(control(tr('procedure_use_draft'), useAction, use));
		return line;
	}
	// M5: a procedure the owner approved is added to one assistant's prompt, on the surfaces ticked.
	// The text is echoed back exactly, and applying needs the owner's own confirmation tick.
	async function procedureSection(s, version) {
		const box = section('procedures', 'procedure_title', 'procedure_hint');
		const choose = picker(box, 'apply_agent', 'procedure-agent');
		const agents = (await call(s, '/agents?prompt=0')).agents || [];
		if (!live(s, version)) return;
		addAgents(choose, agents, false);
		const shown = el('div', null, 'procedure-current');
		const editor = field(box, 'procedure_text');
		editor.rows = 5;
		const ticks = {};
		for (const surface of SURFACES) {
			ticks[surface] = tickbox(box, 'procedure_surface_' + surface, 'procedure-surface-' + surface);
			ticks[surface].checked = surface === 'dm';
		}
		const confirm = tickbox(box, 'procedure_confirm', 'procedure-confirm');
		// M6: apply together with the skill fix being reviewed, as one bundle (private chat only).
		const together = tickbox(box, 'bundle_with_skill', 'procedure-bundle');

		async function reload() {
			shown.replaceChildren();
			if (!choose.value) return;
			const agent = encodeURIComponent(choose.value);
			const data = await call(s, '/improvement-agent-procedures?agent=' + agent);
			const packs = (await call(s, '/improvement-agent-bundles?agent=' + agent)).bundles || [];
			if (!live(s, version)) return;
			const inBundle = new Set(
				packs
					.filter((x) => x.state === 'active')
					.flatMap((x) => x.members.map((m) => m.pointer_id)),
			);
			for (const pack of packs.filter((x) => x.state === 'active' || x.state === 'suspended')) {
				const line = el('div', null, 'bundle-' + pack.bundle_id);
				line.append(el('p', `${tr('bundle_title')} · ${tr('state_' + pack.state)}`));
				if (pack.state === 'suspended') line.append(el('p', tr('bundle_reason_' + pack.reason)));
				if (pack.state === 'active') {
					const undo = guarded(s, async () => {
						const path = at('/improvement-agent-bundles/', pack.bundle_id, '/revert');
						const body = { expected_generation: pack.generation };
						await post(s, path, body, 'bundle-revert-' + pack.bundle_id);
						say(s, 'reverted_ok');
						await reload();
					});
					line.append(control(tr('revert'), 'bundle-revert-' + pack.bundle_id, undo));
				}
				shown.append(line);
			}
			const overlays = data.overlays || [];
			const procedures = data.procedures || [];
			for (const overlay of overlays.filter((x) => x.state !== 'reverted')) {
				const source = procedures.find((x) => x.procedure_id === overlay.procedure_id);
				const line = el('div', null, 'procedure-overlay-' + overlay.overlay_id);
				const where = overlay.surfaces.map((x) => tr('procedure_surface_' + x)).join(', ');
				line.append(el('p', `${tr('state_' + overlay.state)} · ${where}`));
				if (overlay.state === 'suspended') {
					line.append(el('p', tr('procedure_reason_' + overlay.reason)));
				}
				if (source) {
					line.append(el('pre', source.text, 'procedure-overlay-text-' + overlay.overlay_id));
				}
				// A bundle member only leaves service with its bundle, so it gets no revert of its own.
				if (overlay.state === 'active' && !inBundle.has(overlay.overlay_id)) {
					const undo = guarded(s, async () => {
						const path = at('/improvement-agent-overlays/', overlay.overlay_id, '/revert');
						const body = { expected_generation: overlay.generation };
						await post(s, path, body, 'procedure-revert-' + overlay.overlay_id);
						say(s, 'reverted_ok');
						await reload();
					});
					line.append(control(tr('revert'), 'procedure-revert-' + overlay.overlay_id, undo));
				}
				shown.append(line);
			}
			// Saved procedures never applied: the owner's drafts, or learned additions held back
			// while another procedure is active.
			const inUse = new Set(overlays.map((x) => x.procedure_id));
			for (const saved of procedures.filter((x) => !inUse.has(x.procedure_id)).slice(0, 5)) {
				const id = saved.procedure_id;
				const heading = tr('procedure_source_' + saved.source);
				shown.append(
					draftLine(
						'procedure-staged-' + id,
						heading,
						saved.text,
						'procedure-staged-draft-' + id,
						editor,
					),
				);
			}
			// Self-review ideas outside what review may change alone: a starting point the owner
			// edits and confirms.
			for (const idea of data.review_proposals || []) {
				const heading = tr('procedure_proposal');
				shown.append(
					draftLine(
						'procedure-proposal-' + idea.id,
						heading,
						idea.text,
						'procedure-draft-' + idea.id,
						editor,
					),
				);
			}
		}

		choose.onchange = () => reload().catch((error) => report(s, error));
		const apply = control(tr('procedure_apply'), 'procedure-apply', async () => {
			const surfaces = SURFACES.filter((x) => ticks[x].checked);
			if (!live(s, version) || apply.disabled || !choose.value || !surfaces.length) return;
			if (!confirm.checked) return;
			apply.disabled = true;
			try {
				if (together.checked && (!s.bundleCandidate || surfaces.join() !== 'dm')) {
					say(s, s.bundleCandidate ? 'bundle_dm_only' : 'bundle_needs_skill');
					apply.disabled = false;
					return;
				}
				const draft = { agent: choose.value, text: editor.value };
				const stagedAs = 'procedure-stage-' + choose.value;
				const staged = (await post(s, '/improvement-agent-procedures', draft, stagedAs)).procedure;
				if (together.checked) {
					const skillHalf = { key: 'skill', kind: 'skill', candidate_id: s.bundleCandidate };
					const procedureHalf = {
						key: 'procedure',
						kind: 'procedure',
						procedure_id: staged.procedure_id,
						surfaces,
					};
					const manifest = {
						members: [skillHalf, procedureHalf],
						depends_on: { procedure: ['skill'] },
					};
					const body = { agent: choose.value, manifest, owner_confirmed: true };
					const operation = 'bundle-apply-' + staged.procedure_id + '-' + s.bundleCandidate;
					await post(s, '/improvement-agent-bundles', body, operation);
					together.checked = false;
				} else {
					const path = at('/improvement-agent-procedures/', staged.procedure_id, '/apply');
					const body = { surfaces, owner_confirmed: true };
					await post(s, path, body, 'procedure-apply-' + staged.procedure_id);
				}
				confirm.checked = false;
				say(s, 'applied_ok');
				await reload();
			} catch (error) {
				report(s, error);
			}
			apply.disabled = false;
		});
		apply.disabled = !agents.length;
		box.append(apply, shown);
		s.applied.append(box);
		await reload();
	}

	// ---- canaries (M3) and automatic scopes ----------------------------------------------------

	function armLine(name, arm) {
		const counts = [
			`${arm.pass} ${tr('verdict_pass')}`,
			`${arm.fail} ${tr('verdict_fail')}`,
			`${arm.exposures} ${tr('canary_exposures')}`,
		];
		return el('p', `${tr('canary_arm_' + name)}: ${counts.join(' · ')}`);
	}
	// M3: one canary under observation. Only the owner's explicit verdicts count, and the server
	// alone decides when there is enough evidence.
	async function showCanary(s, row, card) {
		const version = s.version;
		const id = row.activation_id;
		const value = (await call(s, at('/improvement-canaries/', id))).canary;
		if (!live(s, version)) return;
		card.querySelector('[data-action="canary-panel-' + id + '"]')?.remove();
		const box = el('div', null, 'canary-panel-' + id);
		card.append(box);
		const seen = value.observation;
		box.append(el('p', `${tr('canary_days')}: ${seen.days} / ${seen.required.days}`));
		box.append(armLine('canary', seen.arms.canary));
		box.append(armLine('control', seen.arms.control));
		box.append(el('p', tr(seen.sufficient ? 'canary_sufficient' : 'canary_insufficient')));
		for (const exposure of value.exposures.filter((x) => !x.verdict).slice(0, 20)) {
			const pair = exposure.session_id + '-' + exposure.message_id;
			const line = el('div', null, 'exposure-' + pair);
			const arm = tr('canary_arm_' + exposure.arm);
			line.append(el('span', when(exposure.at, 'toLocaleString') + ' · ' + arm));
			for (const verdict of ['pass', 'fail']) {
				const judge = guarded(s, async () => {
					const body = {
						session_id: exposure.session_id,
						message_id: exposure.message_id,
						verdict,
					};
					const operation = 'verdict-' + id + exposure.session_id + exposure.message_id;
					await post(s, at('/improvement-canaries/', id, '/verdicts'), body, operation);
					await refreshApplied(s);
				});
				line.append(control(tr('verdict_' + verdict), 'verdict-' + verdict + '-' + pair, judge));
			}
			box.append(line);
		}
		const promote = control(tr('canary_promote'), 'promote-' + id, async () => {
			if (!live(s, version) || promote.disabled) return;
			promote.disabled = true;
			try {
				const body = { expected_generation: value.generation };
				await post(s, at('/improvement-canaries/', id, '/promote'), body, 'promote-' + id);
				await refreshApplied(s);
			} catch (error) {
				report(s, error);
				promote.disabled = false;
			}
		});
		promote.disabled = !seen.sufficient || value.state !== 'canary';
		box.append(promote);
	}
	async function autoScopes(s, version) {
		const data = await call(s, forTarget('/improvement-auto-scopes', s));
		if (!live(s, version)) return;
		for (const scope of (data.grants || []).filter((x) => x.status === 'active')) {
			const line = el('div', null, 'grant-' + scope.grant_id);
			const who = scope.selector.agent_slug || scope.selector.agent_key;
			line.append(el('p', `${tr('auto_scope')}: ${who} · ${scope.allocation_pct}%`));
			const revoke = guarded(s, async () => {
				const path = at('/improvement-auto-scopes/', scope.grant_id, '/revoke');
				const body = { expected_generation: scope.generation };
				await post(s, path, body, 'revoke-grant-' + scope.grant_id);
				await refreshApplied(s);
			});
			line.append(control(tr('auto_scope_revoke'), 'revoke-grant-' + scope.grant_id, revoke));
			s.applied.append(line);
		}
	}
	async function applyBlock(s, shownRow, version) {
		const authority = shownRow.edit_authority;
		// Only an exact, approved candidate that is on screen right now may be bundled.
		s.bundleCandidate = null;
		if (shownRow.keep_base || !authority) return;
		if (authority.status !== 'active' || authority.kind !== 'exact_diff') return;
		s.bundleCandidate = shownRow.candidate_id; // M6: the skill half of an assistant bundle
		const box = el('div', null, 'apply');
		box.append(el('h4', tr('apply_title')));
		explain(box, tr('apply_hint'));
		const choose = picker(box, 'apply_agent', 'apply-agent');
		const share = picker(box, 'apply_share', 'apply-share');
		for (const pct of SHARE_CHOICES) {
			const option = el(
				'option',
				pct === 100 ? tr('apply_share_all') : tr('canary') + ' ' + pct + '%',
			);
			option.value = String(pct);
			share.append(option);
		}
		share.value = '100'; // By default the whole chat of the assistant: the M2E manual apply.
		const agents = (await call(s, '/agents?prompt=0')).agents || [];
		if (!live(s, version)) return;
		addAgents(choose, agents, true);
		const apply = control(tr('apply_button'), 'apply-candidate', async () => {
			if (!live(s, version) || apply.disabled || !choose.value) return;
			apply.disabled = true;
			try {
				const pct = Number(share.value) || 100;
				const body = {
					candidate_id: shownRow.candidate_id,
					agent_slug: choose.value,
					...(pct < 100 ? { allocation_pct: pct } : {}),
				};
				const operation = 'apply-' + shownRow.candidate_id + '-' + choose.value + '-' + pct;
				await post(s, '/improvement-activations', body, operation);
				say(s, 'applied_ok');
				await refreshApplied(s);
			} catch (error) {
				report(s, error);
			}
			apply.disabled = false;
		});
		apply.disabled = !agents.length;
		box.append(apply);
		const grant = control(tr('auto_scope_grant'), 'grant-auto', async () => {
			if (!live(s, version) || grant.disabled || !choose.value) return;
			grant.disabled = true;
			try {
				const body = {
					target_id: s.context.target_id,
					agent_slug: choose.value,
					allocation_pct: 10,
				};
				const operation = 'grant-' + s.context.target_id + '-' + choose.value;
				await post(s, '/improvement-auto-scopes', body, operation);
				await refreshApplied(s);
			} catch (error) {
				report(s, error);
			}
			grant.disabled = false;
		});
		grant.disabled = !agents.length;
		box.append(grant);
		explain(box, tr('auto_scope_hint'));
		if (!agents.length) box.append(el('p', tr('no_agents')));
		s.review.append(box);
		if (window.NaotaAgentPicker) window.NaotaAgentPicker.enhance(choose, { title: t('ap.title') });
	}

	// ---- reviewing one candidate ---------------------------------------------------------------

	async function openReview(s, candidateId) {
		const version = s.version;
		s.review.replaceChildren();
		say(s, 'loading');
		s.bundleCandidate = null; // a bundle can only ever take the candidate on screen
		try {
			const path = at('/improvement-candidates/', candidateId, '/review');
			const value = (await call(s, path, {})).review;
			const beforeBytes = await verified(value.before);
			const afterBytes = await verified(value.after);
			const row = (await listCandidates(s)).find((x) => x.candidate_id === candidateId);
			if (!live(s, version)) return;
			const consistent =
				row &&
				value.candidate_id === row.candidate_id &&
				value.before.hash === row.base_hash &&
				value.after.hash === row.content_hash &&
				value.metadata.base_generation === row.base_generation;
			if (!consistent) throw Error('candidate_metadata_changed');
			showExact(s, s.review, tr('before'), value.before, beforeBytes, 'before');
			showExact(s, s.review, tr('after'), value.after, afterBytes, 'after');
			for (const key of REASONING_FIELDS) {
				const text = Array.isArray(value[key]) ? value[key].join('\n') : value[key];
				s.review.append(el('h4', tr(key)), el('pre', text));
			}
			s.review.append(el('p', tr('semantic_pending')));
			const authorize = control(tr('authorize'), 'authorize', async () => {
				if (!live(s, version) || authorize.disabled) return;
				authorize.disabled = true;
				try {
					const body = {
						expected_generation: row.base_generation,
						before_hash: value.before.hash,
						after_hash: value.after.hash,
					};
					const grantPath = at('/improvement-candidates/', candidateId, '/authorize');
					await post(s, grantPath, body, 'authorize-' + candidateId);
					// Re-read the authority as it is now; a past event is never shown as current.
					await openReview(s, candidateId);
				} catch (error) {
					report(s, error);
				}
			});
			authorize.disabled =
				!contextOpen(s) || row.context_grant.status !== 'active' || !!row.edit_authority;
			s.review.append(authorize);
			const authority = row.edit_authority;
			if (authority && authority.status === 'active') {
				const revoke = control(tr('revoke'), 'revoke', async () => {
					if (!live(s, version) || revoke.disabled) return;
					revoke.disabled = true;
					try {
						const revokePath = at(
							'/improvement-edit-authorities/',
							authority.authority_id,
							'/revoke',
						);
						const body = { expected_generation: authority.generation };
						await post(s, revokePath, body, 'revoke-' + authority.authority_id);
						await openReview(s, candidateId);
					} catch (error) {
						report(s, error);
					}
				});
				s.review.append(revoke);
			}
			await applyBlock(s, row, version);
			if (!live(s, version)) return;
			say(s, row.edit_authority ? authorityKey(row.edit_authority) : 'proposal');
		} catch (error) {
			if (live(s, version)) {
				s.review.replaceChildren();
				report(s, error);
			}
		}
	}

	// ---- writing a new candidate ---------------------------------------------------------------

	// A textarea selection counts UTF-16 units over text whose CRLF became LF. Map the offsets back
	// to the original string, refuse a split surrogate pair, then count UTF-8 bytes.
	function byteRange(raw, shown, start, end) {
		let flattened = '';
		const offsets = [0];
		let i = 0;
		while (i < raw.length) {
			if (raw[i] === '\r' && raw[i + 1] === '\n') {
				flattened += '\n';
				i += 2;
			} else {
				flattened += raw[i];
				i += 1;
			}
			offsets.push(i);
		}
		const usable =
			shown === flattened &&
			Number.isInteger(start) &&
			Number.isInteger(end) &&
			start <= end &&
			offsets[end] !== undefined;
		if (!usable) throw Error('selection_changed');
		const whole = (n) =>
			n === 0 ||
			n === raw.length ||
			!(HIGH_SURROGATE.test(raw[n - 1]) && LOW_SURROGATE.test(raw[n]));
		if (!whole(offsets[start]) || !whole(offsets[end])) throw Error('split_character');
		const bytesBefore = (n) => utf8.encode(raw.slice(0, n)).length;
		return [bytesBefore(offsets[start]), bytesBefore(offsets[end])];
	}
	async function prepareForm(s) {
		const version = s.version;
		s.form.replaceChildren();
		try {
			if (!contextOpen(s)) throw Error('context_unavailable');
			const path = at('/improvement-candidate-baselines/', s.context.experiment_id, '/review');
			const base = (await call(s, path, { target_id: s.context.target_id })).review;
			const bytes = await verified(base.baseline);
			if (!live(s, version)) return;
			if (
				base.target_id !== s.context.target_id ||
				base.base_generation !== s.context.base_generation
			) {
				throw Error('baseline_changed');
			}
			showExact(s, s.form, tr('before'), base.baseline, bytes, 'baseline');
			const source = field(s.form, 'baseline-selection');
			source.value = base.baseline.text;
			source.readOnly = true;
			source.rows = 8;
			const start = field(s.form, 'start', 'input');
			const end = field(s.form, 'end', 'input');
			start.value = String(base.editable_start);
			end.value = String(base.baseline.byte_size);
			const replacement = field(s.form, 'replacement');
			const useSelection = () => {
				if (!live(s, version)) return;
				try {
					const span = byteRange(
						base.baseline.text,
						source.value,
						source.selectionStart,
						source.selectionEnd,
					);
					start.value = String(span[0]);
					end.value = String(span[1]);
				} catch (error) {
					report(s, error);
				}
			};
			s.form.append(control(tr('use_selection'), 'use-selection', useSelection));
			const reasons = {};
			for (const key of REASONING_FIELDS) reasons[key] = field(s.form, key);
			const angle = el('select', null, 'angle');
			for (const key of ['execution', 'domain_process']) {
				const option = el('option', tr(key));
				option.value = key;
				angle.append(option);
			}
			angle.value = 'execution';
			const angleLabel = el('label', tr('angle'));
			angleLabel.append(angle);
			s.form.append(angleLabel);
			const draft = () => ({
				experiment_id: s.context.experiment_id,
				patch: {
					version: 1,
					target_id: base.target_id,
					base_revision_id: base.base_revision_id,
					before_hash: base.baseline.hash,
					operation: 'replace_body_region',
					start: Number(start.value),
					end: Number(end.value),
					replacement: replacement.value,
					hypothesis: reasons.hypothesis.value,
					failure_signature: reasons.failure_signature.value,
					expected_behavior: reasons.expected_behavior.value,
					possible_regressions: reasons.possible_regressions.value
						.split(/\r?\n/)
						.filter((x) => x.trim()),
					evidence_refs: [],
					angle: angle.value,
				},
			});
			const stage = control(tr('stage'), 'stage', async () => {
				if (!live(s, version) || stage.disabled) return;
				stage.disabled = true;
				let saved = false;
				try {
					const data = await post(s, '/improvement-candidates', draft(), 'stage');
					saved = true;
					await listCandidates(s);
					s.form.replaceChildren();
					await openReview(s, data.candidate.candidate_id);
				} catch (error) {
					if (!live(s, version)) return;
					// Once the server stored it, retrying would stage a duplicate: ask for a refresh.
					if (saved) say(s, 'staged_refresh_required');
					else {
						report(s, error);
						stage.disabled = false;
					}
				}
			});
			stage.disabled = s.rows.length >= 2;
			s.form.append(stage);
			const declare = async () => {
				if (!live(s, version)) return;
				try {
					const body = {
						experiment_id: s.context.experiment_id,
						base_revision_id: base.base_revision_id,
						start: Number(start.value),
						end: Number(end.value),
						expected_target_generation: base.base_generation,
					};
					await post(s, '/improvement-edit-regions', body, 'region');
					say(s, 'region_authorized');
				} catch (error) {
					report(s, error);
				}
			};
			s.form.append(control(tr('declare_region'), 'declare-region', declare));
			say(s, 'semantic_pending');
		} catch (error) {
			if (live(s, version)) report(s, error);
		}
	}

	// ---- contexts, panel shell, learning sections ----------------------------------------------

	async function loadContexts(s) {
		if (s.more) {
			s.more.remove();
			s.more = null;
		}
		try {
			const listPath = '/improvement-candidate-contexts?slug=' + encodeURIComponent(s.slug);
			const page = (await call(s, listPath)).contexts;
			s.contexts = page.items;
			s.choose.replaceChildren();
			s.contexts.forEach((row, index) => {
				const option = el('option', contextTitle(row));
				option.value = String(index);
				s.choose.append(option);
			});
			s.choose.value = '0';
			const switchContext = async () => {
				reset(s);
				s.context = s.contexts[Number(s.choose.value)];
				const version = s.version;
				s.prepare.disabled = !contextOpen(s);
				if (s.context) await listCandidates(s);
				else s.list.replaceChildren();
				if (!live(s, version)) return;
				if (s.context && window.NaotaImprovementExperiments) {
					s.experiments = window.NaotaImprovementExperiments.mount({
						parent: s.experimentArea,
						brain: s.brain,
						context: s.context,
						isCurrent: () => live(s, version),
						review: (id) => openReview(s, id),
						refreshCandidates: () => listCandidates(s),
					});
					await s.experiments.ready;
					if (!live(s, version)) return;
				}
				let key = 'semantic_pending';
				if (!s.context) key = 'no_contexts';
				else if (!contextOpen(s)) key = 'stale';
				say(s, key);
			};
			s.choose.onchange = guarded(s, switchContext);
			await switchContext();
			if (!page.next_cursor) return;
			const more = control(tr('more_contexts'), 'more-contexts', async () => {
				try {
					const nextPath = listPath + '&cursor=' + encodeURIComponent(page.next_cursor);
					const next = (await call(s, nextPath)).contexts;
					page.next_cursor = next.next_cursor;
					for (const row of next.items) {
						const option = el('option', contextTitle(row));
						option.value = String(s.contexts.length);
						s.contexts.push(row);
						s.choose.append(option);
					}
					more.disabled = !page.next_cursor;
				} catch (error) {
					report(s, error);
				}
			});
			s.more = more;
			s.panel.append(more);
		} catch (error) {
			report(s, error);
		}
	}
	function trapFocus(panel, e) {
		if (e.key === 'Escape') dispose();
		if (e.key !== 'Tab') return;
		const focusable = Array.from(panel.querySelectorAll(FOCUSABLE)).filter(
			(x) => !x.disabled && !x.hidden,
		);
		const first = focusable[0];
		const last = focusable[focusable.length - 1];
		const wraps = e.shiftKey ? document.activeElement === first : document.activeElement === last;
		if (focusable.length && wraps) {
			e.preventDefault();
			(e.shiftKey ? last : first).focus();
		}
	}
	function shell(brain, slug, isCurrent) {
		dispose();
		const panel = el('section');
		panel.className = 'improvement-candidate-panel';
		panel.setAttribute('role', 'dialog');
		panel.setAttribute('aria-modal', 'true');
		panel.setAttribute('aria-label', tr('title'));
		const s = {
			brain,
			slug,
			isCurrent,
			panel,
			version: ++panelSerial,
			events: new Map(),
			rows: [],
			requests: new Set(),
		};
		openPanel = s;
		panel.append(el('h2', tr('title')), control(tr('close'), 'close', dispose));
		explain(panel, tr('scope_hint'));
		s.status = el('p', tr('loading'), 'status');
		s.status.setAttribute('role', 'status');
		panel.append(s.status);
		document.body.append(panel);
		// Close on its own once the brain or the page behind the panel changes.
		s.watch = setInterval(() => {
			if (openPanel === s && !live(s)) dispose();
		}, 250);
		panel.onkeydown = (e) => trapFocus(panel, e);
		s.status.tabIndex = -1;
		s.status.focus();
		return s;
	}
	function loopExamplesText(examples) {
		if (!examples.ok) {
			const fresh = examples.reason === 'examples_need_fresh_sealed';
			return tr(fresh ? 'loop_examples_fresh' : 'loop_examples_missing');
		}
		return fill(tr('loop_examples'), [
			['{t}', examples.tuning],
			['{q}', examples.qualification],
			['{n}', examples.estimated_calls],
		]);
	}
	// Self-learning for this skill: with examples saved next to it, Naota proposes, tests and picks a
	// version, and the owner applies it. Context reloads bump s.version, so this section only checks
	// that the panel itself is still open.
	async function selfLearning(s) {
		const again = () => {
			if (live(s)) selfLearning(s);
		};
		let data;
		try {
			data = await call(s, '/improvement-loops?slug=' + encodeURIComponent(s.slug));
		} catch (error) {
			// A refusal or an older server means no section; an abort from a context reload retries.
			if (error && error.status) return;
			if (live(s)) setTimeout(again, POLL_MS);
			return;
		}
		if (!live(s)) return;
		const box = s.loop;
		box.replaceChildren(el('h3', tr('loop_title')));
		explain(box, tr('loop_hint'));
		const run = (data.runs || [])[0];
		const running = run && run.state === 'running';
		if (data.protected) box.append(el('p', tr('loop_protected'), 'loop-protected'));
		else box.append(el('p', loopExamplesText(data.examples), 'loop-examples'));
		const start = control(tr('loop_start'), 'loop-start', async () => {
			if (!live(s) || start.disabled) return;
			start.disabled = true;
			try {
				await post(s, '/improvement-loops', { slug: s.slug }, 'loop-start-' + s.slug);
			} catch (error) {
				report(s, error);
			}
			await selfLearning(s);
		});
		start.disabled = !!(data.protected || !data.examples.ok || running);
		box.append(start);
		if (!run) return;
		if (running) {
			const latest = (run.progress || []).slice(-1)[0];
			const phase = tr(run.cancel_requested ? 'loop_stopping' : 'loop_running');
			const suffix = latest && latest.version ? ' · ' + latest.version : '';
			box.append(el('p', phase + suffix, 'loop-state'));
			if (!run.cancel_requested) {
				const cancel = guarded(s, async () => {
					await post(
						s,
						at('/improvement-loops/', run.run_id, '/cancel'),
						{},
						'loop-cancel-' + run.run_id,
					);
					await selfLearning(s);
				});
				box.append(control(tr('loop_cancel'), 'loop-cancel', cancel));
			}
			setTimeout(again, POLL_MS);
			return;
		}
		if (run.state === 'failed' || run.state === 'cancelled') {
			let key = 'loop_failed';
			if (run.state === 'cancelled') key = 'loop_cancelled';
			else if (String(run.error || '').startsWith('engine_unavailable'))
				key = 'loop_engine_unavailable';
			box.append(el('p', tr(key), 'loop-state'));
			return;
		}
		const result = run.result || {};
		const verdict = result.report || {};
		const reused = verdict.reason === 'sealed_set_reused';
		const verdictKey = reused
			? 'loop_sealed_reused'
			: 'loop_verdict_' + (verdict.verdict || 'keep_base');
		box.append(el('p', tr(verdictKey), 'loop-state'));
		if (verdict.outcomes) {
			const summary = fill(tr('loop_outcomes'), [
				['{w}', verdict.outcomes.win],
				['{t}', verdict.outcomes.tie],
				['{l}', verdict.outcomes.loss],
				['{b}', Math.round(100 * verdict.base_pass_rate)],
				['{c}', Math.round(100 * verdict.candidate_pass_rate)],
			]);
			box.append(el('p', summary, 'loop-outcomes'));
		}
		const ready =
			result.chosen && result.chosen !== 'base' && verdict.verdict === 'helped' && !run.applied_at;
		if (ready) {
			box.append(el('pre', result.chosen_text, 'loop-text'));
			const apply = control(tr('loop_apply'), 'loop-apply', async () => {
				if (!live(s) || apply.disabled) return;
				apply.disabled = true;
				try {
					await post(
						s,
						at('/improvement-loops/', run.run_id, '/apply'),
						{},
						'loop-apply-' + run.run_id,
					);
					say(s, 'loop_applied');
					await selfLearning(s);
				} catch (error) {
					report(s, error);
					apply.disabled = false;
				}
			});
			box.append(apply);
		} else if (run.applied_at) box.append(el('p', tr('loop_applied'), 'loop-applied'));
	}
	function autoStateKey(row) {
		if (row.undone_at) return 'auto_undone';
		if (row.applied) return 'auto_applied';
		if (row.proposed) return 'auto_proposed';
		if (row.state === 'running') return 'auto_running';
		if (row.state === 'failed') return 'auto_failed';
		if (row.state === 'skipped') return 'auto_skipped';
		return 'auto_kept';
	}
	// Learning from chat: what Naota changed by itself across the brain, with undo. Nothing to start.
	async function autoLearned(s) {
		let data;
		try {
			data = await call(s, '/auto-learning');
		} catch {
			return; // an older server or a refusal: no section
		}
		if (!live(s)) return;
		const box = s.auto;
		box.replaceChildren(el('h3', tr('auto_title')));
		explain(box, tr('auto_hint'));
		const stats = data.stats || {};
		const openMistakes = Object.values(stats.mistakes || {}).reduce((sum, n) => sum + n, 0);
		const line = fill(tr('auto_stats'), [
			['{p}', String(stats.pending || 0)],
			['{m}', String(openMistakes)],
		]);
		box.append(el('p', line, 'auto-stats'));
		const recent = (data.history || []).slice(0, 10);
		if (!recent.length) {
			box.append(el('p', tr('auto_empty'), 'auto-empty'));
			return;
		}
		for (const row of recent) {
			const entry = el('div', null, 'auto-run-' + row.id);
			const step = row.kind === 'workflow' ? ' #' + (row.step + 1) : '';
			const what = tr('auto_kind_' + row.kind) + ' ' + row.slug + step;
			const stamp = when(row.started_at, 'toLocaleString');
			entry.append(el('p', stamp + ' · ' + what + ' · ' + tr(autoStateKey(row))));
			if (row.proposed) {
				const adopt = guarded(s, async () => {
					await post(s, at('/auto-learning/', row.id, '/apply'), {}, 'auto-apply-' + row.id);
					say(s, 'auto_apply_done');
					await autoLearned(s);
				});
				entry.append(control(tr('auto_apply'), 'auto-apply-' + row.id, adopt));
			}
			if (row.applied && !row.undone_at) {
				const undo = guarded(s, async () => {
					await post(s, at('/auto-learning/', row.id, '/undo'), {}, 'auto-undo-' + row.id);
					say(s, 'auto_undo_done');
					await autoLearned(s);
				});
				entry.append(control(tr('auto_undo'), 'auto-undo-' + row.id, undo));
			}
			box.append(entry);
		}
	}

	// ---- public entry points -------------------------------------------------------------------

	async function openSkill({ brain, slug, isCurrent }) {
		const s = shell(brain, slug, isCurrent);
		s.auto = el('div', null, 'auto-learning');
		s.panel.append(s.auto);
		await autoLearned(s);
		s.loop = el('div', null, 'self-learning');
		s.panel.append(s.loop);
		await selfLearning(s);
		s.choose = picker(s.panel, 'context', 'context');
		s.prepare = control(tr('load_baseline'), 'load-baseline', () => prepareForm(s));
		s.prepare.disabled = true;
		s.panel.append(s.prepare);
		const capture = async () => {
			if (!live(s)) return;
			reset(s);
			s.prepare.disabled = true;
			try {
				await post(s, '/improvement-targets/capture', { kind: 'skill', slug: s.slug }, 'capture');
				await loadContexts(s);
			} catch (error) {
				report(s, error);
			}
		};
		s.panel.append(control(tr('capture'), 'capture', capture));
		s.list = el('div');
		s.form = el('div');
		s.review = el('div');
		s.applied = el('div', null, 'activations');
		s.panel.append(s.list, s.applied, s.form, s.review);
		s.experimentArea = el('div');
		s.panel.append(s.experimentArea);
		const artifacts = el('details');
		artifacts.append(el('summary', tr('artifact')));
		const trial = field(artifacts, 'trial_id', 'input');
		trial.type = 'text';
		const attempt = field(artifacts, 'attempt', 'input');
		attempt.value = '1';
		attempt.min = '1';
		const inspect = () => {
			const number = Number(attempt.value);
			if (live(s) && trial.value.trim() && Number.isSafeInteger(number) && number > 0) {
				return openArtifact({
					brain: s.brain,
					trialId: trial.value.trim(),
					attempt: number,
					isCurrent: s.isCurrent,
				});
			}
			report(s, { status: 400 });
		};
		artifacts.append(control(tr('review_artifact'), 'review-artifact', inspect));
		s.panel.append(artifacts);
		await loadContexts(s);
	}
	async function openArtifact({ brain, trialId, attempt, isCurrent }) {
		const s = shell(brain, '', isCurrent);
		try {
			const path = at('/improvement-trials/', trialId, '/artifact-review');
			const value = (await call(s, path, { attempt })).review;
			const bytes = await verified(value.artifact);
			const fixtures = [];
			for (const entry of value.fixtures) {
				const exactFixture = {
					text: entry.text,
					hash: entry.fixture_hash,
					byte_size: entry.byte_size,
				};
				fixtures.push([entry, await verified(exactFixture)]);
			}
			if (!live(s)) return;
			s.panel.append(
				el('h3', tr('task')),
				el('pre', value.task),
				el('h3', tr('contract')),
				el('pre', JSON.stringify(value.contract, null, 2)),
			);
			showExact(s, s.panel, tr('artifact'), value.artifact, bytes, 'artifact');
			fixtures.forEach(([entry, raw], index) => {
				const facts = Object.fromEntries(FIXTURE_FACTS.map((key) => [key, entry[key]]));
				s.panel.append(el('pre', JSON.stringify(facts, null, 2), 'fixture-' + index + '-metadata'));
				const shownFixture = {
					text: entry.text,
					hash: entry.fixture_hash,
					byte_size: entry.byte_size,
				};
				showExact(s, s.panel, tr('fixture'), shownFixture, raw, 'fixture-' + index);
			});
			say(s, 'artifact_review_only');
		} catch (error) {
			report(s, error);
		}
	}
	window.NaotaImprovementCandidates = { open: openSkill, openArtifact, close: dispose };
})();
