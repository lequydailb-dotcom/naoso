/* plan-limit.js - the plan usage ring in the composer.
 * It replaced the old Fast mode bolt (that control now lives in the Effort popover) and only appears
 * for brains running on a plan the user already pays for: Claude Code on its signed-in session, and
 * ChatGPT through Codex. The ring fills to the higher of the two meters (the 5-hour session and the
 * week) and goes amber, then red, as either nears its limit. A click opens both meters with their
 * reset times, in the spirit of Claude's "Plan usage limits". The numbers come from GET /plan-limits
 * (server/plan_limits.py).
 * The pure helpers (which brain, which level, the reset wording) are tested under node.
 */
(function () {
	'use strict';
	// Model picker provider id -> brain key in the /plan-limits reply.
	// Grok Build and Antigravity send no meter, so their ring stays grey and only goes red after the
	// CLI has refused a turn for plan quota (server: plan_limits.ghi_het).
	const BRAIN = {
		'anthropic-cli': 'claude',
		'openai-oauth': 'codex',
		'grok-cli': 'grok',
		'antigravity-cli': 'agy',
	};
	const BRAND = { claude: 'Claude', codex: 'ChatGPT', grok: 'Grok', agy: 'Antigravity' };
	// Whole dictionary keys, one per brain: the i18n test looks for literal keys, so none are built
	// by joining strings.
	const NONE_KEY = {
		claude: 'lim.none_claude',
		codex: 'lim.none_codex',
		grok: 'lim.none_grok',
		agy: 'lim.none_agy',
	};
	// Defaults matching plan_limits.CANH_BAO and SAT; the server also sends its own thresholds.
	const WARN_AT = 50;
	const BAD_AT = 80;
	const HOUR = 3600;
	const DAY_MS = 86400000;
	const CLOCK = { hour: '2-digit', minute: '2-digit' };

	const brainOf = (provider, plan) => {
		const brain = BRAIN[provider];
		if (!brain) return '';
		const offPlan = plan && plan[provider] === false;
		return offPlan ? '' : brain;
	};

	const level = (pct, warn, bad) => {
		const value = Number(pct) || 0;
		if (value >= (bad || BAD_AT)) return 'bad';
		if (value >= (warn || WARN_AT)) return 'warn';
		return 'ok';
	};

	// Seconds left before a reset -> { key, vars } for the "resets in ..." line; beyond a day, the
	// weekday and clock time are shown instead.
	const resetParts = (resetsAt, now) => {
		const left = Math.max(0, Math.round(Number(resetsAt) - now));
		if (!resetsAt || !left) return null;
		const hours = Math.floor(left / HOUR);
		const minutes = Math.floor((left % HOUR) / 60);
		if (hours >= 24) return { key: 'lim.reset_at', when: resetsAt };
		if (hours >= 1) return { key: 'lim.reset_hm', vars: { h: hours, m: minutes } };
		return { key: 'lim.reset_m', vars: { m: Math.max(1, minutes) } };
	};

	// After switching models, a refusal on the previous one used to leave the ring red. A model id is
	// cut down to the part that tells two picks apart, and two ids may name the same model; the rule
	// is the one in plan_limits.same_model.
	const modelKey = (id) => {
		const tail = String(id || '')
			.trim()
			.toLowerCase()
			.split('/')
			.pop();
		const bare = tail.replace(/\[[^\]]*\]$/, '').replace(/[-@]\d{8}$/, '');
		return bare.startsWith('claude-') ? bare.slice('claude-'.length) : bare;
	};

	const sameModel = (a, b) => {
		const first = modelKey(a);
		const second = modelKey(b);
		if (!first || !second || first === second) return true;
		const [shorter, longer] = first.length < second.length ? [first, second] : [second, first];
		return !shorter.includes('-') && longer.startsWith(shorter + '-');
	};

	// Should a refusal colour THIS model red? Not if another model was refused: that one hit its own
	// limit (Opus, Fable credits...) and the plan's meters decide here. A refusal known to belong to
	// one model (`scoped`) only applies when the current model is known and matches.
	const hetApplies = (het, model) => {
		if (!het) return false;
		if (!het.scoped) return sameModel(het.model || '', model || '');
		return Boolean(het.model && model && sameModel(het.model, model));
	};

	// Shown beside "Plan usage limits": the brand, plus the plan if the server named it ("Claude · Max").
	const whoText = (brain, plan) => {
		const brand = BRAND[brain] || '';
		return plan ? `${brand} · ${plan}` : brand;
	};

	const api = { brainOf, level, resetParts, whoText, NONE_KEY, sameModel, hetApplies };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof document === 'undefined') return;

	const byId = (id) => document.getElementById(id);
	const tw = (key, vars) => (window.t ? window.t(key, vars) : key);
	const locale = () => (window.NaotaI18n && window.NaotaI18n.locale()) || 'vi-VN';
	const clockOf = (date) => date.toLocaleTimeString(locale(), CLOCK);

	const state = {
		data: null,
		provider: '',
		model: '',
		inflight: null,
		fetchedAt: 0,
		planNames: {},
	};

	const current = () => {
		const brain = brainOf(state.provider, state.data && state.data.plan);
		const meters = brain && state.data ? state.data[brain] : null;
		return { brain, d: meters, het: Boolean(meters && hetApplies(meters.het, state.model)) };
	};

	const resetText = (meter) => {
		const parts = resetParts(meter && meter.resets_at, Date.now() / 1000);
		if (!parts) return meter && meter.moi ? tw('lim.fresh') : '';
		if (parts.key !== 'lim.reset_at') return tw(parts.key, parts.vars);
		const at = new Date(parts.when * 1000);
		const day = at.toLocaleDateString(locale(), { weekday: 'short' });
		return tw('lim.reset_at', { when: day + ' ' + clockOf(at) });
	};

	const isPopOpen = () => {
		const pop = byId('limitPop');
		return Boolean(pop && !pop.hidden);
	};

	const closePop = () => {
		const pop = byId('limitPop');
		const button = byId('limitBtn');
		if (pop) pop.hidden = true;
		if (button) button.setAttribute('aria-expanded', 'false');
	};

	const ringLines = (view, meters) => {
		const lines = [tw('lim.title')];
		if (view.het) lines.push(tw('lim.het_short'));
		if (meters && meters.five_hour)
			lines.push(tw('lim.session') + ': ' + meters.five_hour.pct + '%');
		if (meters && meters.seven_day) lines.push(tw('lim.week') + ': ' + meters.seven_day.pct + '%');
		if (!meters) {
			const meterless = view.brain === 'grok' || view.brain === 'agy';
			lines.push(meterless ? tw('lim.no_meter') : tw('lim.none_short'));
		}
		return lines;
	};

	const paintRing = () => {
		const button = byId('limitBtn');
		if (!button) return;
		const view = current();
		button.hidden = !view.brain;
		// Phone (2026-11-11): the ring is the left end of the single pill it shares with the model and
		// Effort chips, so the row must know it is present to round its right corners.
		const row = button.parentElement;
		if (row) row.classList.toggle('has-ring', Boolean(view.brain));
		if (!view.brain) {
			closePop();
			return;
		}
		const limits = state.data && state.data.nguong;
		const meters = view.d;
		// A refusal on another model: the ring shows only the meters (older servers send no meter_*
		// fields and keep their own value).
		const metersOnly = meters && meters.het && !view.het && meters.meter_muc;
		let pct = 0;
		let shade = 'none';
		if (meters) {
			pct = metersOnly ? meters.meter_max : meters.max;
			const told = metersOnly ? meters.meter_muc : meters.muc;
			shade = told || level(pct, limits && limits.canh_bao, limits && limits.sat);
		}
		button.dataset.muc = shade;
		const fill = button.querySelector('.lim-fg');
		const floor = meters ? 3 : 0;
		if (fill) fill.setAttribute('stroke-dasharray', Math.max(floor, Math.min(100, pct)) + ' 100');
		const lines = ringLines(view, meters);
		button.title = lines.join('\n');
		button.setAttribute('aria-label', lines.join(', '));
		if (isPopOpen()) paintPop();
	};

	const meterRow = (meter, limits) => {
		if (!meter) return '';
		const tone = level(meter.pct, limits && limits.canh_bao, limits && limits.sat);
		const resetSlot = resetText(meter) ? '<div class="lim-reset"></div>' : '';
		return [
			'<div class="lim-row"><div class="lim-row-h"><span class="lim-name"></span>',
			`<span class="lim-pct lim-${tone}"></span></div>`,
			'<div class="lim-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" ',
			`aria-valuenow="${meter.pct}"><i class="lim-${tone}" style="width:${Math.min(100, meter.pct)}%"></i></div>`,
			resetSlot,
			'</div>',
		].join('');
	};

	const popMarkup = (view, meters, limits, hasMeter) => {
		let html =
			'<div class="lim-head"><span class="lim-h"></span><span class="lim-who"></span></div>';
		if (view.het)
			html += '<div class="lim-het"><p class="lim-het-h"></p><p class="lim-het-r"></p></div>';
		if (meters && meters.het && !view.het) html += '<p class="lim-het-o"></p>';
		if (hasMeter) {
			html += meterRow(meters.five_hour, limits) + meterRow(meters.seven_day, limits);
			html += '<p class="lim-at"></p>';
		} else {
			html += '<p class="lim-none"></p>';
		}
		return html;
	};

	const fillRefusal = (pop, view, refusal) => {
		const when = clockOf(new Date(refusal.at * 1000));
		if (!view.het) {
			pop.querySelector('.lim-het-o').textContent = tw('lim.het_other', {
				model: refusal.model,
				time: when,
			});
			return;
		}
		pop.querySelector('.lim-het-h').textContent = tw('lim.het', { time: when });
		pop.querySelector('.lim-het-r').textContent = refusal.reset
			? resetText({ resets_at: refusal.reset })
			: tw('lim.het_no_reset', { brand: BRAND[view.brain] });
	};

	const fillMeters = (pop, meters) => {
		const shown = [];
		if (meters.five_hour) shown.push([meters.five_hour, tw('lim.session')]);
		if (meters.seven_day) shown.push([meters.seven_day, tw('lim.week')]);
		// Inside the phone sheet each meter is a single line (name, reset time, percent), so the
		// percent stands alone; the full "used" wording stays as tooltip and for screen readers.
		const inSheet = Boolean(pop.closest && pop.closest('.cp-sheet.is-open'));
		pop.querySelectorAll('.lim-row').forEach((rowEl, index) => {
			const [meter, label] = shown[index];
			rowEl.querySelector('.lim-name').textContent = label;
			const pctEl = rowEl.querySelector('.lim-pct');
			const used = tw('lim.used', { n: meter.pct });
			pctEl.textContent = inSheet ? meter.pct + '%' : used;
			if (inSheet) {
				pctEl.title = used;
				pctEl.setAttribute('aria-label', used);
			}
			const resetEl = rowEl.querySelector('.lim-reset');
			if (resetEl) resetEl.textContent = resetText(meter);
		});
		const readAt = new Date((meters.at || 0) * 1000);
		const stale = Date.now() - readAt.getTime() > DAY_MS;
		const dated = stale ? ' ' + readAt.toLocaleDateString(locale()) : '';
		pop.querySelector('.lim-at').textContent = tw('lim.at', { time: clockOf(readAt) + dated });
	};

	const paintPop = () => {
		const pop = byId('limitPop');
		if (!pop) return;
		const view = current();
		const meters = view.d;
		const limits = state.data && state.data.nguong;
		const hasMeter = meters && (meters.five_hour || meters.seven_day);
		pop.innerHTML = popMarkup(view, meters, limits, hasMeter);
		pop.querySelector('.lim-h').textContent = tw('lim.title');
		pop.querySelector('.lim-who').textContent = whoText(
			view.brain,
			state.planNames[view.brain] || '',
		);
		if (meters && meters.het) fillRefusal(pop, view, meters.het);
		if (hasMeter) {
			fillMeters(pop, meters);
			return;
		}
		// Claude or ChatGPT before their first turn, or Grok and Antigravity, which never send a meter.
		pop.querySelector('.lim-none').textContent = tw(NONE_KEY[view.brain]);
	};

	const openPop = () => {
		const pop = byId('limitPop');
		const button = byId('limitBtn');
		if (!pop || !button) return;
		try {
			const bar = window.NaotaModelBar;
			if (bar && bar.closeAll) bar.closeAll();
		} catch (err) {}
		pop.hidden = false;
		button.setAttribute('aria-expanded', 'true');
		paintPop();
		const card = pop.offsetParent;
		const maxLeft = card ? Math.max(8, card.clientWidth - pop.offsetWidth - 8) : 8;
		pop.style.left = Math.min(button.offsetLeft, maxLeft) + 'px';
		refresh(true, true);
	};

	// Phone sheet (model-picker.js): both meters as one panel of the sheet, with no positioning and
	// without closing anything else.
	function showInSheet() {
		const pop = byId('limitPop');
		const button = byId('limitBtn');
		if (!pop || !current().brain) return false;
		pop.hidden = false;
		pop.style.left = '';
		if (button) button.setAttribute('aria-expanded', 'true');
		paintPop();
		refresh(true, true);
		return true;
	}

	// True while model-picker.js owns the three chips (on a phone, or while its sheet is open): it
	// then opens and closes this panel itself.
	const sheetOwns = () => {
		try {
			const bar = window.NaotaModelBar;
			return Boolean(bar && bar.sheetOwns && bar.sheetOwns());
		} catch (err) {
			return false;
		}
	};

	const remember = (reply) => {
		if (reply) state.data = reply;
		const named = reply && reply.ten_goi;
		if (named) {
			Object.keys(named).forEach((brain) => {
				if (named[brain]) state.planNames[brain] = named[brain];
			});
		}
		state.fetchedAt = Date.now();
		paintRing();
		return state.data;
	};

	// withNames: opening the popover also asks the server to name each plan (it may run
	// `claude auth status`).
	const refresh = (force, withNames) => {
		if (state.inflight) return state.inflight;
		if (!force && Date.now() - state.fetchedAt < 15000) return Promise.resolve(state.data);
		const query = withNames ? '?goi=1' : '';
		state.inflight = fetch('/plan-limits' + query)
			.then((res) => (res.ok ? res.json() : null))
			.then(remember)
			.catch(() => state.data)
			.then((settled) => {
				state.inflight = null;
				return settled;
			});
		return state.inflight;
	};

	// model-picker.js calls this on every composer repaint with the model it shows. A new provider
	// or model reads the meters again: choosing a model clears the old refusal on the server, and
	// the ring must not stay red from it.
	const setProvider = (nextProvider, nextModel) => {
		const changed = (nextProvider || '') !== state.provider || (nextModel || '') !== state.model;
		state.provider = nextProvider || '';
		state.model = nextModel || '';
		paintRing();
		if (BRAIN[state.provider] && (!state.data || changed)) refresh(true);
	};

	const insideOf = (target, selector) => Boolean(target.closest && target.closest(selector));

	document.addEventListener('click', (event) => {
		if (sheetOwns()) return;
		if (insideOf(event.target, '#limitBtn')) {
			if (isPopOpen()) closePop();
			else openPop();
			return;
		}
		if (isPopOpen() && !insideOf(event.target, '#limitPop')) closePop();
	});

	document.addEventListener('keydown', (event) => {
		if (event.key !== 'Escape' || !isPopOpen() || sheetOwns()) return;
		closePop();
		const button = byId('limitBtn');
		if (button) button.focus();
	});

	window.addEventListener('naota:i18n', paintRing);

	Object.assign(api, {
		setProvider,
		refresh: () => refresh(true),
		close: closePop,
		showInSheet,
	});
	window.NaotaPlanLimit = api;
})();
