// model-picker.js: the model chip and the Effort chip under the chat box (every provider).
// Front end only: it reads and writes through /settings and /provider/models, which the server already has.
//
// Each chat keeps its own model. Picking a model inside an open chat pins it to that chat
// (POST /sessions/{id}/model); reopening the chat later shows the same model, and a pick made in
// another chat or tab never drags it along. A chat nobody pinned keeps following the main model.
(function () {
	'use strict';

	// The thinking levels, in order. They must match engine.REASONING_LEVELS on the server, or a level
	// the server does not know is quietly turned into "off" while the chip still claims it is on.
	const EFFORT_LEVELS = ['off', 'low', 'medium', 'high', 'xhigh', 'ultra'];
	// i18n key of the short label each level shows on the chip.
	const CHIP_LABEL_KEY = {
		off: 'eff.off',
		low: 'eff.low',
		medium: 'eff.medium',
		high: 'eff.high',
		xhigh: 'eff.xhigh',
		ultra: 'eff.ultra',
	};
	// FAST_NOTE_BEGIN
	// Whether a brain has Fast mode, and which tooltip explains it (see composer-plus-fast-mode).
	// For Claude only Opus 5.5, Opus 5 and Opus 4.8 qualify; a blank model is Claude Code's default, Opus, so it does too.
	function fastNote(provider, model) {
		const id = String(model || '').toLowerCase();
		// "opus" is Claude Code's alias for Opus 5.5. Same test as server/fast_mode.py: the version is the end of the id
		// or is followed by a -YYYYMMDD date.
		const opusFamily =
			!id || id === 'opus' || /opus-(?:5-5|4-8|5)(?=$|-\d{8}(?!\d)|[^-\d.])/.test(id);
		const yes = (note) => ({ supported: true, note: note });
		const no = (note) => ({ supported: false, note: note });
		switch (provider) {
			case 'anthropic-cli':
				return opusFamily ? yes('fast.claude') : no('fast.model_none');
			case 'anthropic-api':
				return opusFamily ? yes('fast.api') : no('fast.model_none');
			case 'openai-oauth':
				return yes('fast.codex');
			case 'openai':
			case 'openrouter':
			case 'gemini':
				return yes('fast.api');
			default:
				return no('fast.none');
		}
	}
	// FAST_NOTE_END

	// What /settings says about models.
	const settings = {
		providers: [],
		main: { provider: '', model: '' },
		reasoning: 'high',
		fast: false,
		defaults: {},
	};
	let agentChat = null; // { slug, level, pinned } when the chat in front belongs to an assistant
	let chatPin = null; // { provider, model } pinned to the open chat; null means it follows the main model
	// The chat has a pin that cannot run (its provider lost its key, a "ghim hỏng"): the server is using the main
	// model meanwhile, so the chip must say that too.
	let pinFailed = false;
	let pinQuotaUntil = 0; // the pinned plan is out of quota until this epoch; the main model answers meanwhile
	let pinChatId = null; // the chat chatPin describes, so a slow answer for an older chat is ignored
	// In an assistant's chat, where its model comes from: "window" = picked in this window, "agent_chat" = the
	// assistant's chat pin (last pick in any chat with it), "agent" = its settings, "" = the main model.
	// Background work only ever uses "agent".
	let pinOrigin = '';
	let draftPin = null; // a model picked while the chat has no id yet; applied as soon as it gets one
	// This window's own Effort (one window never changes another). null = follow the setting: the assistant's level
	// in an assistant's chat, the card's level otherwise.
	let chatEffort = null;
	let draftEffort = null; // Effort picked before the chat has an id
	// Where the chat in front really runs (server `_route_view`): provider, model, name, fallback, reason, until,
	// limited {provider: epoch}, selected_*. Comes from /sessions/{id}/meta or /chat/route, then from each turn's
	// "route" frame. null = not known, and the chip shows the chosen model.
	let liveRoute = null;
	let routeRecheck = null; // timer that reads the route again when a resting card's quota is due back
	const routeSeen = {}; // chat id -> {provider, fallback} of its last turn, for the one-line notices
	let openProvider = null; // provider expanded in the list; "" = all folded (its name was clicked again)
	let searchText = '';

	const shortModel = (m) =>
		(m || '')
			.split('/')
			.pop()
			.replace(/^(claude-|gpt-)/, '')
			.slice(0, 26) || window.t('models.mp_default');
	const providerFirstWord = (label) => (label || '').split(' ')[0];
	const knownDefault = (pid) => (settings.defaults || {})[pid];
	// The chip shows a model name only. With no model set the provider's default runs: name it when the server told us
	// which one, else let the provider's name stand in rather than a bare "Default".
	function chipText(choice, provider) {
		if (choice.model) return prettyModel(choice.model);
		if (knownDefault(choice.provider)) return prettyModel(settings.defaults[choice.provider]);
		return provider ? providerFirstWord(provider.label) : 'Model';
	}
	const PLAN_PROVIDERS = ['anthropic-cli', 'openai-oauth', 'grok-cli', 'antigravity-cli'];
	function defaultModelText(pid) {
		if (knownDefault(pid)) return window.t('models.mp_default_is', { m: settings.defaults[pid] });
		if (PLAN_PROVIDERS.indexOf(pid) >= 0) return window.t('models.mp_default_cli');
		return window.t('models.mp_default');
	}
	// A friendly name from a model id, pure so a node test can call it:
	// "claude-opus-4-8-20260101" -> "Opus 4.8", "gpt-5.1-codex" -> "GPT-5.1 codex", "openai/gpt-4o" -> "GPT-4o",
	// "gemini-2.5-pro" -> "Gemini 2.5 pro".
	function prettyModel(id) {
		const bare = String(id || '')
			.split('/')
			.pop()
			.replace(/[-@]\d{8}$/, '')
			.replace(/^claude-/, '');
		const family = /^(opus|sonnet|haiku|fable)((?:-\d{1,2})*)(.*)$/i.exec(bare);
		if (family) {
			const [, name, versionPart, rest] = family;
			const version = versionPart ? ' ' + versionPart.slice(1).replace(/-/g, '.') : '';
			const head = name.charAt(0).toUpperCase() + name.slice(1).toLowerCase();
			return (head + version + rest.replace(/-/g, ' ')).trim();
		}
		if (/^gpt-/i.test(bare)) {
			const spaced = ('GPT-' + bare.slice(4)).replace(/-(?=[a-z])/g, ' ');
			return spaced.replace(/^GPT /, 'GPT-');
		}
		const words = bare.replace(/[-:]/g, ' ');
		return words && words.charAt(0).toUpperCase() + words.slice(1);
	}
	const byId = (id) => document.getElementById(id);
	function sessionsApi(method, fallback) {
		try {
			return (window.NaotaSessions && window.NaotaSessions[method]()) || fallback;
		} catch (e) {
			return fallback;
		}
	}
	const openChatId = () => sessionsApi('current', null);
	const openBrain = () => sessionsApi('brain', '');
	// The model the chat in front is set to use: its own pin beats the main model.
	const chosenModel = () => chatPin || draftPin || settings.main;
	// What the composer DISPLAYS: the fallback card really answering when there is one, else the choice. The chip,
	// the tick in the list, the Effort lock, the Fast bolt, the usage ring and `/model` all follow it, while the choice
	// itself stays put so the chat returns to it once the quota is back.
	const displayedModel = () =>
		liveRoute && liveRoute.fallback
			? { provider: liveRoute.provider, model: liveRoute.model || '' }
			: chosenModel();
	// A fallback card that answers brings its own Effort setting with it.
	const fallbackHasEffort = () => !!(liveRoute && liveRoute.fallback && liveRoute.reasoning);
	// The Effort shown and set: the fallback card's own while it answers; else this window's, then the draft, then the
	// assistant's level in its chat or the main level.
	function displayedEffort() {
		if (fallbackHasEffort()) return liveRoute.reasoning;
		return chatEffort || draftEffort || (agentChat ? agentChat.level : settings.reasoning);
	}

	// Fire-and-forget POST of a form; a network error is swallowed, the next read shows the real state.
	async function postForm(url, fields) {
		const form = new FormData();
		Object.keys(fields).forEach((name) => form.append(name, fields[name]));
		try {
			await fetch(url, { method: 'POST', body: form });
		} catch (e) {}
	}
	const chatUrl = (chatId, tail) => '/sessions/' + encodeURIComponent(chatId) + tail;

	async function postModelSettings(patch) {
		await postForm('/settings', { section: 'model', data: JSON.stringify(patch) });
	}
	async function postChatEffort(chatId, level) {
		await postForm(chatUrl(chatId, '/reasoning'), { level: level || '', brain: openBrain() });
	}
	// The server creates the chat's row when there is none yet, which is why the brain goes along.
	async function postChatModel(chatId, provider, model) {
		await postForm(chatUrl(chatId, '/model'), {
			provider: provider,
			model: model || '',
			brain: openBrain(),
		});
	}

	// A Naota Core chat's pin IS Naota Core's pin, also shown as the Model of its card on the Partners page (the
	// agent editor). One window event keeps that page in step.
	const CORE_EVENT = 'naota:core-model';
	const inCoreChat = () => !!(agentChat && agentChat.slug === 'naota-core');
	function announceCoreChange() {
		if (!inCoreChat()) return;
		try {
			window.dispatchEvent(new CustomEvent(CORE_EVENT, { detail: { from: 'chat' } }));
		} catch (e) {}
	}

	async function fetchSettings() {
		try {
			const body = await (await fetch('/settings')).json();
			const model = body.model || {};
			settings.providers = model.providers || [];
			settings.main = model.main || { provider: 'anthropic-cli', model: '' };
			settings.reasoning = model.reasoning || 'high';
			settings.fast = model.fast === true;
			settings.defaults = (model.routing || {}).defaults || {};
		} catch (e) {}
	}

	function forgetChatPin() {
		chatPin = null;
		pinFailed = false;
		pinQuotaUntil = 0;
		agentChat = null;
		pinOrigin = '';
		chatEffort = null;
	}

	// Take what the chat's meta says about its pin, its Effort and its assistant.
	function readChatMeta(meta) {
		// pin_ok === false: the pin is still saved but cannot run (no key); the server falls back to the main model.
		pinFailed = !!(meta.pinned_provider && meta.pin_ok === false);
		pinQuotaUntil = meta.pin_limited_until || 0;
		// In an assistant's chat the Effort chip starts from that assistant's level (medium by default); `pinned` says
		// that level is the assistant's chat pin.
		agentChat = meta.agent_slug
			? {
					slug: meta.agent_slug,
					level: meta.agent_reasoning || 'medium',
					pinned: !!meta.agent_reasoning_pinned,
				}
			: null;
		pinOrigin = meta.pin_source || '';
		chatEffort = meta.pinned_reasoning || null;
		chatPin =
			meta.pinned_provider && !pinFailed
				? { provider: meta.pinned_provider, model: meta.pinned_model || '' }
				: null;
	}

	// Ask whether the open chat has its own model. When the owner hops between chats quickly, only the answer for the
	// newest one is used.
	async function fetchChatPin() {
		const chatId = openChatId();
		pinChatId = chatId;
		if (!chatId) {
			forgetChatPin();
			await reloadRoute();
			return;
		}
		draftPin = null;
		draftEffort = null;
		try {
			const resp = await fetch(chatUrl(chatId, '/meta'));
			const meta = resp.ok ? await resp.json() : null;
			if (pinChatId !== chatId) return; // another chat was opened meanwhile
			applyRoute((meta && meta.route) || null);
			readChatMeta(meta || {});
		} catch (e) {
			if (pinChatId !== chatId) return;
			forgetChatPin();
			applyRoute(null);
		}
	}

	// FALLBACK_BEGIN
	// Remember the route. While a card rests, read it again a few seconds after its quota is due back, so the chip
	// turns green on its own (the server returns to the chosen model by itself; nothing saved was changed).
	function applyRoute(next) {
		liveRoute = next && next.provider ? next : null;
		if (routeRecheck) {
			clearTimeout(routeRecheck);
			routeRecheck = null;
		}
		const backAt = liveRoute && liveRoute.fallback ? Number(liveRoute.until || 0) : 0;
		if (!backAt) return;
		const delay = backAt * 1000 - Date.now() + 5000;
		if (delay <= 0 || delay >= 6 * 3600 * 1000) return;
		routeRecheck = setTimeout(async () => {
			routeRecheck = null;
			await reloadRoute();
			drawChips();
		}, delay);
	}
	// Re-read the route alone, leaving the pin as it is: an open chat's from its meta, an empty chat's from
	// /chat/route (where its first turn would go, in case the main card is out of quota).
	async function reloadRoute() {
		const chatId = openChatId();
		try {
			const resp = await fetch(chatId ? chatUrl(chatId, '/meta') : '/chat/route');
			const body = resp.ok ? await resp.json() : null;
			if (openChatId() !== chatId) return;
			applyRoute(chatId ? body && body.route : body);
		} catch (e) {}
	}
	// A reset time: "14:30" today, "06/11 14:30" on another day.
	function resetClock(epoch) {
		const when = new Date(Number(epoch) * 1000);
		if (isNaN(when.getTime())) return '';
		const two = (n) => String(n).padStart(2, '0');
		const clock = two(when.getHours()) + ':' + two(when.getMinutes());
		if (when.toDateString() === new Date().toDateString()) return clock;
		return two(when.getDate()) + '/' + two(when.getMonth() + 1) + ' ' + clock;
	}
	// Chip tooltip while a fallback card answers: the chosen model and why it is not running, then the one running.
	function fallbackTooltip(r, chosenProvider, runningProvider) {
		let why = window.t('mpick.route_unavailable');
		if (r.reason === 'quota') {
			why = r.until
				? window.t('mpick.route_quota_until', { time: resetClock(r.until) })
				: window.t('mpick.route_quota');
		} else if (r.reason === 'signin') {
			why = window.t('mpick.route_signin');
		}
		const chosenName = chosenProvider
			? chosenProvider.label
			: r.selected_name || r.selected_provider;
		const chosen = chosenName + ' · ' + (r.selected_model || defaultModelText(r.selected_provider));
		const runningName = runningProvider ? runningProvider.label : r.name || r.provider;
		const running = runningName + ' · ' + (r.model || defaultModelText(r.provider));
		return (
			window.t('mpick.route_chosen', { model: chosen, why: why }) +
			'\n' +
			window.t('mpick.route_running', { model: running })
		);
	}
	// The line a turn's "route" frame adds to the chat, or "". The first turn on a fallback card says so, and so does
	// the first turn back on the chosen card; nothing repeats turn after turn, and a rerouted turn has its line already.
	function routeNotice(chatId, frame) {
		const before = routeSeen[chatId];
		routeSeen[chatId] = { provider: frame.provider, fallback: !!frame.fallback };
		if (frame.rerouted) return '';
		const wasFallback = !!(before && before.fallback);
		if (!frame.fallback) {
			return wasFallback ? window.t('mpick.route_back', { nha: frame.name || frame.provider }) : '';
		}
		const sameCard = wasFallback && before.provider === frame.provider;
		return sameCard ? '' : frame.content || '';
	}
	// Tags beside a provider in the list: resting out of quota, signed out, and the one a fallback turn runs on.
	function tag(kind, label, tip) {
		const title = tip === undefined ? '' : ' title="' + escapeHtml(tip) + '"';
		return ' <span class="mb-tag ' + kind + '"' + title + '>' + escapeHtml(label) + '</span>';
	}
	function providerRouteTags(pid) {
		if (!liveRoute) return '';
		let out = '';
		const restingUntil = liveRoute.limited && liveRoute.limited[pid];
		if (restingUntil) {
			out += tag(
				'is-limited',
				window.t('mpick.tag_limited'),
				window.t('mpick.route_quota_until', { time: resetClock(restingUntil) }),
			);
		}
		// A lost sign-in needs the owner rather than a wait, so it gets its own tag, never "out of quota until".
		const signedOut = Array.isArray(liveRoute.signed_out) && liveRoute.signed_out.indexOf(pid) >= 0;
		if (signedOut) {
			out += tag(
				'is-limited',
				window.t('mpick.tag_signed_out'),
				window.t('mpick.tag_signed_out_tip'),
			);
		}
		if (liveRoute.fallback && liveRoute.provider === pid) {
			out += tag('is-running', window.t('mpick.tag_running'));
		}
		return out;
	}
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
	// FALLBACK_END

	const findProvider = (pid) => settings.providers.find((p) => p.id === pid);

	// Second half of the chip tooltip: where the chat's model comes from.
	function pinTooltip() {
		if (chatPin) {
			let key = 'mpick.pin_title';
			if (inCoreChat()) key = 'mpick.core_pin_title';
			else if (agentChat && pinOrigin === 'agent_chat') key = 'mpick.agent_chat_pin_title';
			else if (agentChat && pinOrigin === 'agent') key = 'mpick.agent_model_title';
			return window.t(key);
		}
		if (pinFailed)
			return window.t(pinQuotaUntil ? 'mpick.pin_limited_title' : 'mpick.pin_broken_title');
		return window.t('mpick.follow_default');
	}

	// The pin icon on the chip (it replaced a "· pinned" text), amber when the pin is broken; spelled out for screen
	// readers in the aria-label.
	function drawPinMark(chip, label, fallbackRoute) {
		chip.classList.toggle('is-pinned', !!chatPin);
		chip.classList.toggle('is-pin-broken', pinFailed && !fallbackRoute);
		chip.classList.toggle('is-fallback', !!fallbackRoute);
		let icon = chip.querySelector('.mb-pin');
		if (!icon) {
			icon = document.createElement('span');
			icon.className = 'mb-pin';
			icon.setAttribute('aria-hidden', 'true');
			icon.innerHTML = typeof ic === 'function' ? ic('pin') : '';
			chip.insertBefore(icon, chip.querySelector('.mb-caret'));
		}
		icon.hidden = !(chatPin || pinFailed);
		let spoken = label;
		if (fallbackRoute) {
			const chosen = fallbackRoute.selected_name || fallbackRoute.selected_provider;
			spoken += ', ' + window.t('mpick.fallback_aria', { nha: chosen });
		}
		if (chatPin) spoken += ', ' + window.t('mpick.pin');
		else if (pinFailed) spoken += ', ' + window.t('mpick.pin_broken');
		chip.setAttribute('aria-label', spoken);
	}

	function drawModelChip() {
		const label = byId('mbModelTxt');
		if (!label) return;
		const choice = chosenModel();
		const provider = findProvider(choice.provider);
		// A fallback card answering puts ITS model on the chip with an amber dot; the tooltip keeps the choice and why
		// it is not running. The choice is not touched and comes back by itself.
		const fallbackRoute = liveRoute && liveRoute.fallback ? liveRoute : null;
		if (fallbackRoute) {
			const runningProvider = findProvider(fallbackRoute.provider);
			label.textContent = chipText(
				{ provider: fallbackRoute.provider, model: fallbackRoute.model },
				runningProvider,
			);
			label.title = fallbackTooltip(
				fallbackRoute,
				findProvider(fallbackRoute.selected_provider),
				runningProvider,
			);
		} else {
			// The model name alone, as the Claude app shows "Opus 5.5"; the provider goes to the tooltip.
			label.textContent = chipText(choice, provider);
			const head = provider
				? provider.label + ' · ' + (choice.model || defaultModelText(choice.provider)) + '\n'
				: '';
			label.title = head + pinTooltip();
		}
		const chip = byId('mbOpen');
		if (chip) drawPinMark(chip, label.textContent, fallbackRoute);
	}

	function drawEffortChip() {
		const text = byId('effTxt');
		if (!text) return;
		const target = displayedModel();
		const slider = window.NaotaEffortSlider;
		// An Antigravity model with the level in its name always runs at that level, so the chip shows it.
		const lockedAt =
			slider && slider.isLocked(target.provider, target.model)
				? slider.lockedLevel(target.model)
				: '';
		const wanted = displayedEffort();
		const level = lockedAt || (EFFORT_LEVELS.indexOf(wanted) >= 0 ? wanted : EFFORT_LEVELS[0]);
		text.textContent = window.t(CHIP_LABEL_KEY[level]);
		const button = byId('effBtn');
		if (!button) return;
		if (agentChat) button.title = window.t('mpick.eff_agent');
		else if (fallbackHasEffort())
			button.title = window.t('mpick.eff_fallback', { nha: liveRoute.name || liveRoute.provider });
		else button.title = '';
	}

	function drawChips() {
		drawModelChip();
		drawEffortChip();
		drawFastMark();
	}

	// Fast mode: its bolt lives in the Effort popover (effort-slider.js); the composer button became the usage ring
	// (plan-limit.js). While Fast mode is on the Effort chip wears a small bolt so it stays visible.
	function fastTooltip(on) {
		const target = displayedModel();
		const note = fastNote(target.provider, target.model);
		// Add the last real state this brain reported (cooldown, a refusal) as one more line.
		const report = fastReports[target.provider];
		const extraKey = note.supported && on ? fastStateLine(report) : '';
		let text = 'Fast mode\n' + window.t(note.note);
		if (extraKey) text += '\n' + window.t(extraKey, { reason: (report && report.reason) || '' });
		return text;
	}
	function drawFastMark() {
		const target = displayedModel();
		const active = fastNote(target.provider, target.model).supported && settings.fast;
		const bolt = byId('effFast');
		if (bolt) bolt.hidden = !active;
		if (effortSlider && effortSlider.refreshFast) effortSlider.refreshFast();
		try {
			if (window.NaotaPlanLimit) window.NaotaPlanLimit.setProvider(target.provider, target.model);
		} catch (e) {}
	}
	// FAST_STATE_BEGIN
	// The tooltip line for the last Fast mode state a brain reported (server: fast_mode.states()).
	function fastStateLine(report) {
		const kind = report && report.state;
		switch (kind) {
			case 'cooldown':
				return 'fast.state_cooldown';
			case 'fallback':
				return 'fast.state_fallback';
			case 'off':
				// Claude Code turns it off with a reason, e.g. out_of_credits when usage credits are disabled.
				if (!report.reason) return '';
				return report.reason === 'out_of_credits' ? 'fast.state_credits' : 'fast.state_off';
			default:
				return '';
		}
	}
	// FAST_STATE_END
	let fastReports = {};
	// Fetched on hover or focus: cheap, and current right after the last turn.
	async function reloadFastReports() {
		try {
			const resp = await fetch('/model/fast-state');
			const body = resp.ok ? await resp.json() : null;
			fastReports = (body && body.states) || {};
		} catch (e) {}
		drawFastMark();
	}

	// A touch screen (phone, tablet): focusing a text box there brings up the on-screen keyboard.
	const isTouchScreen = () => {
		try {
			return window.matchMedia('(pointer: coarse)').matches;
		} catch (e) {
			return false;
		}
	};
	let drawSeq = 0; // only the newest draw may write into the list; one that waited on the network and lost is dropped

	// The row on top of the list in an assistant's chat that runs on its own model: it brings the chat back to
	// following the main model (or, for a partner, the model and level in its settings).
	function showFollowRow() {
		if (!agentChat) return false;
		if (pinFailed) return true;
		if (inCoreChat()) return !!chatPin;
		const ownPick = chatPin && (pinOrigin === 'window' || pinOrigin === 'agent_chat');
		return !!(ownPick || chatEffort || agentChat.pinned);
	}

	async function drawModelList() {
		const pop = byId('mbPop');
		if (!pop) return;
		if (openProvider == null) {
			openProvider = displayedModel().provider || settings.main.provider || 'anthropic-cli';
		}
		const seq = ++drawSeq;
		// model-list.js draws the body (search box, providers, models, lock row); the Studio side uses the same one for
		// an assistant's model. A provider whose list is not loaded yet draws a "loading" row at once and fills in when
		// the network answers (its promises land in `cho`), so the list never opens blank while Codex is slow.
		const listOptions = {
			providers: settings.providers,
			expanded: openProvider,
			filter: searchText,
			selected: displayedModel(), // the tick goes on the model really answering
			searchId: 'mbSearch',
			short: shortModel,
			mark: (p) => (p.is_main ? ' ' + ic('check', { cls: 'ic-ok' }) : '') + providerRouteTags(p.id),
			noWait: true,
			connectedOnly: true, // the chat picker lists connected providers only
		};
		let html = await window.NaotaModelList.render(listOptions);
		if (seq !== drawSeq || pop.hidden) return;
		if (showFollowRow()) {
			const icon = typeof ic === 'function' ? ic('rotate-cw') : '';
			const words = window.t(inCoreChat() ? 'mpick.follow_main' : 'mpick.follow_agent');
			html = '<button type="button" class="mb-follow">' + icon + ' ' + words + '</button>' + html;
		}
		// Typing in the search box keeps the cursor there across redraws. A freshly opened list only grabs focus on a
		// real keyboard: on a phone focus raises the on-screen keyboard over half the list, and people just tap a model.
		const typing = !!document.activeElement && document.activeElement.id === 'mbSearch';
		pop.innerHTML = html;
		const search = byId('mbSearch');
		if (search) {
			search.oninput = () => {
				searchText = search.value;
				drawModelList();
			};
			if (typing || !isTouchScreen()) {
				search.focus();
				search.selectionStart = search.selectionEnd = search.value.length;
			}
		}
		if (!listOptions.cho.length) return;
		await Promise.all(listOptions.cho);
		if (seq === drawSeq && !pop.hidden) drawModelList();
	}

	// Tapping a chip while typing in the chat box: lower the keyboard first so it does not cover the list.
	function hideSoftKeyboard() {
		if (!isTouchScreen()) return;
		const focused = document.activeElement;
		if (focused && focused !== document.body && typeof focused.blur === 'function') focused.blur();
	}
	// The chips sit under the card on its right, so a popover opens over its chip (like Effort and usage), kept inside
	// the card; on a narrow phone a popover at the chip's left edge would run off the screen.
	function alignOverChip(pop, chipButton) {
		const card = pop.offsetParent;
		const maxLeft = card ? Math.max(8, card.clientWidth - pop.offsetWidth - 8) : 8;
		const left = chipButton ? Math.min(chipButton.offsetLeft, maxLeft) : 8;
		pop.style.left = left + 'px';
	}
	function openModelList() {
		const pop = byId('mbPop');
		if (!pop) return;
		if (usesSheet()) {
			showSheet('model');
			return;
		}
		closeEffort();
		closePlusMenu();
		closeUsage();
		hideSoftKeyboard();
		pop.hidden = false;
		drawModelList();
		alignOverChip(pop, byId('mbOpen'));
	}
	function closeModelList() {
		if (sheetShown()) {
			hideSheet();
			return;
		}
		const pop = byId('mbPop');
		if (pop) pop.hidden = true;
	}
	function modelListOpen() {
		const pop = byId('mbPop');
		return pop && !pop.hidden;
	}

	// Where a slider move goes. While a fallback card with its own setting answers: that card's Effort (on the Models
	// page; the chosen card keeps its own). Otherwise this window only; the Models page, the assistant's file and other
	// chats are left alone.
	async function applyEffort(level) {
		if (fallbackHasEffort()) {
			const pid = liveRoute.provider;
			liveRoute.reasoning = level;
			drawChips();
			await postModelSettings({ profile: { provider: pid, reasoning: level } });
			await fetchSettings(); // that card may be MAIN, whose Effort is the chat's main level
			drawChips();
			return;
		}
		const chatId = openChatId();
		if (!chatId) {
			draftEffort = level;
			drawChips();
			return;
		}
		chatEffort = level;
		draftEffort = null;
		drawChips();
		await postChatEffort(chatId, level);
	}

	// The Effort chip has its own small popover with a slider, apart from the model list.
	let effortSlider = null;
	// Put the slider into #effPop; the computer's popover and the phone's sheet both use it.
	function mountSlider() {
		const pop = byId('effPop');
		const button = byId('effBtn');
		const api = window.NaotaEffortSlider;
		if (!pop || !api) return false;
		if (effortSlider) {
			effortSlider.destroy();
			effortSlider = null;
		}
		const target = displayedModel();
		pop.hidden = false;
		pop.style.left = '';
		const locked = api.isLocked(target.provider, target.model);
		if (button) button.setAttribute('aria-expanded', 'true');
		const fast = fastNote(target.provider, target.model);
		effortSlider = api.mount(pop, {
			value: displayedEffort(),
			fast: {
				supported: fast.supported,
				on: settings.fast,
				title: fastTooltip,
				onHover: () => {
					if (settings.fast) reloadFastReports();
				},
				onToggle: async (on) => {
					settings.fast = on;
					drawFastMark();
					await postModelSettings({ fast: settings.fast });
				},
			},
			locked: locked,
			lockedValue: locked ? api.lockedLevel(target.model) : '',
			onChange: applyEffort,
		});
		return true;
	}
	function openEffort() {
		if (usesSheet()) {
			showSheet('eff');
			return;
		}
		closeModelList();
		closePlusMenu();
		closeUsage();
		if (!mountSlider()) return;
		alignOverChip(byId('effPop'), byId('effBtn'));
		if (effortSlider.focus) effortSlider.focus();
	}
	function unmountSlider() {
		if (effortSlider) {
			effortSlider.destroy();
			effortSlider = null;
		}
		const pop = byId('effPop');
		if (pop) pop.hidden = true;
		const button = byId('effBtn');
		if (button) button.setAttribute('aria-expanded', 'false');
	}
	function closeEffort() {
		if (sheetShown()) {
			hideSheet();
			return;
		}
		unmountSlider();
	}
	function effortOpen() {
		const pop = byId('effPop');
		return pop && !pop.hidden;
	}

	// SHEET_BEGIN
	// The phone sheet. Up to 860px wide the usage ring, the model chip and the Effort chip read as ONE pill
	// (style.css), and a tap on one of them slides up ONE sheet showing that chip's panel. The panels are the very
	// elements a computer opens as popovers (#limitPop, #effPop, #mbPop), so both widths share every rule.
	const phoneQuery = (() => {
		try {
			return window.matchMedia('(max-width: 860px)');
		} catch (e) {
			return null;
		}
	})();
	const usesSheet = () => !!(phoneQuery && phoneQuery.matches && byId('cpSheet'));
	const sheetShown = () => {
		const sheet = byId('cpSheet');
		return !!(sheet && sheet.classList.contains('is-open'));
	};
	// The chip that opens each panel, and the title each panel puts on the sheet.
	const SHEET_PANELS = ['model', 'eff', 'limit'];
	const SHEET_TRIGGERS = ['mbOpen', 'effBtn', 'limitBtn'];
	const SHEET_TITLE_KEYS = { model: 'cps.model', eff: 'eff.title', limit: 'lim.title' };
	const triggerOf = (panel) => byId(SHEET_TRIGGERS[SHEET_PANELS.indexOf(panel)] || 'mbOpen');
	let sheetOrigin = null; // where #cpSheet sat in the card, so closing puts it back
	let sheetPanel = '';
	const DIALOG_ATTRS = { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'cpSheetTitle' };
	// Center the model in use inside its scrolling panel; it is seldom among the first rows.
	function scrollToCurrent(pop) {
		const current = sheetShown() && pop.querySelector('.mb-item.cur');
		if (!current) return;
		const centred =
			current.offsetTop - pop.offsetTop - (pop.clientHeight - current.offsetHeight) / 2;
		pop.scrollTop = Math.max(0, centred);
	}
	function showSheet(panel) {
		const sheet = byId('cpSheet');
		const pop = byId('mbPop');
		const card = byId('cpSheetCard');
		if (!sheet || !pop || sheetShown()) return;
		const part = SHEET_TITLE_KEYS[panel] ? panel : 'model';
		closePlusMenu();
		hideSoftKeyboard();
		// Covering the whole screen, the sheet moves out of the card into <body> while open, so no clipping or
		// transformed ancestor (the Chat page slot, a sliding page) can cut it or drag it along.
		sheetOrigin = { parent: sheet.parentNode, next: sheet.nextSibling };
		document.body.appendChild(sheet);
		sheet.classList.add('is-open');
		sheet.dataset.part = part;
		sheetPanel = part;
		const title = byId('cpSheetTitle');
		if (title) title.textContent = window.t(SHEET_TITLE_KEYS[part]);
		if (card) {
			Object.keys(DIALOG_ATTRS).forEach((name) => card.setAttribute(name, DIALOG_ATTRS[name]));
			card.style.transform = '';
		}
		if (part === 'eff') {
			mountSlider();
		} else if (part === 'limit') {
			try {
				const usage = window.NaotaPlanLimit;
				if (usage && usage.showInSheet) usage.showInSheet();
			} catch (e) {}
		} else {
			pop.hidden = false;
			drawModelList()
				.then(() => scrollToCurrent(pop))
				.catch(() => {});
		}
		const trigger = triggerOf(part);
		if (trigger) trigger.setAttribute('aria-expanded', 'true');
		const closer = byId('cpSheetClose');
		if (closer && !isTouchScreen()) {
			try {
				closer.focus({ preventScroll: true });
			} catch (e) {}
		}
	}
	function hideSheet() {
		const sheet = byId('cpSheet');
		if (!sheet || !sheetShown()) return;
		const pop = byId('mbPop');
		const card = byId('cpSheetCard');
		sheet.classList.remove('is-open');
		if (pop) pop.hidden = true;
		unmountSlider();
		closeUsage();
		if (card) {
			Object.keys(DIALOG_ATTRS).forEach((name) => card.removeAttribute(name));
			card.style.transform = '';
		}
		SHEET_TRIGGERS.forEach((id) => {
			const trigger = byId(id);
			if (trigger) trigger.setAttribute('aria-expanded', 'false');
		});
		const home = sheetOrigin;
		if (home && home.parent) {
			const stillThere = home.next && home.next.parentNode === home.parent;
			home.parent.insertBefore(sheet, stillThere ? home.next : null);
		}
		sheetOrigin = null;
		sheetPanel = '';
		delete sheet.dataset.part;
		searchText = '';
	}
	// A phone rotated past 860px, or a window dragged wider: popovers take over from the sheet.
	if (phoneQuery) {
		const onWidthChange = () => {
			if (sheetShown() && !phoneQuery.matches) hideSheet();
		};
		if (phoneQuery.addEventListener) phoneQuery.addEventListener('change', onWidthChange);
		else if (phoneQuery.addListener) phoneQuery.addListener(onWidthChange);
	}
	// Dragging the sheet's head down closes it (the grabber hints at that); a short pull springs back.
	(function () {
		const CLOSE_AFTER_PX = 70;
		let startY = null;
		let pulled = 0;
		const sheetCard = () => byId('cpSheetCard');
		const finish = (shut) => {
			startY = null;
			const card = sheetCard();
			if (card) {
				card.classList.remove('is-dragging');
				card.style.transform = '';
			}
			if (shut) hideSheet();
		};
		document.addEventListener('pointerdown', (e) => {
			const target = e.target;
			if (!sheetShown() || !target.closest) return;
			if (!target.closest('#cpSheetHead') || target.closest('#cpSheetClose')) return;
			startY = e.clientY;
			pulled = 0;
			const card = sheetCard();
			if (card) card.classList.add('is-dragging');
		});
		document.addEventListener('pointermove', (e) => {
			if (startY == null) return;
			pulled = Math.max(0, e.clientY - startY);
			const card = sheetCard();
			if (card) card.style.transform = 'translateY(' + pulled + 'px)';
		});
		document.addEventListener('pointerup', () => {
			if (startY != null) finish(pulled > CLOSE_AFTER_PX);
		});
		document.addEventListener('pointercancel', () => {
			if (startY != null) finish(false);
		});
	})();
	// SHEET_END

	// POP_ANCHOR_BEGIN
	// The owner, 14/11/2026: "ấn vào model trong khung cộng sự popup bị nhảy lên trên khá xa với khung khiến cho việc
	// lựa chọn model bị khó khăn". The composer's popovers (model list, Effort, usage, the + menu) used to open above
	// the WHOLE card: with a tall card (a file attached, several lines typed) they floated far from the chip, and a long
	// model list ran past the top of the chat column and lost its first rows. Now they open just above their row and
	// stop at the top of the visible area; style.css reads the CSS variables set here. The phone sheet is outside the
	// card and unaffected.
	const ANCHORED_POPOVERS = ['mbPop', 'effPop', 'limitPop', 'plusMenu'];
	const GAP_PX = 6; // space between a popover and its row, as there was between a popover and the card
	const MIN_ROOM_PX = 160; // always room for a few rows, even in a very short window
	// The highest point a popover may reach: below the global header and inside every ancestor that clips overflow
	// (the console view, a page body), or its first rows get cut off.
	function visibleTop(card) {
		let top = 0;
		const header = document.querySelector('.hud-top');
		if (header) {
			const box = header.getBoundingClientRect();
			if (box.height) top = box.bottom;
		}
		for (let node = card.parentElement; node && node !== document.body; node = node.parentElement) {
			const style = getComputedStyle(node);
			const clips = style.overflowX !== 'visible' || style.overflowY !== 'visible';
			if (clips) top = Math.max(top, node.getBoundingClientRect().top);
		}
		return top;
	}
	// The row has no box of its own (display: contents), so the mic and send group (#cpRight) marks where it starts:
	// the + menu still opens right above the card's last line. The model list, Effort and usage open just above THEIR
	// chips under the card, over the card itself like Claude's, instead of with the whole card in between.
	function positionPopovers() {
		const card = byId('hudVoice');
		const row = byId('cpRight');
		const under = byId('cpUnder');
		if (!card || !row || row.offsetParent !== card) return;
		const cardHeight = card.clientHeight;
		card.style.setProperty(
			'--cp-pop-bottom',
			Math.max(GAP_PX, cardHeight - row.offsetTop + GAP_PX) + 'px',
		);
		const chipRow = under && under.offsetParent === card ? under : row;
		const ceiling = visibleTop(card);
		const roomAbove = (el) => Math.floor(el.getBoundingClientRect().top - GAP_PX - ceiling - 8);
		card.style.setProperty('--cp-pop-room', Math.max(MIN_ROOM_PX, roomAbove(row)) + 'px');
		card.style.setProperty('--cp-chip-pop-bottom', cardHeight - chipRow.offsetTop + GAP_PX + 'px');
		card.style.setProperty('--cp-chip-pop-room', Math.max(MIN_ROOM_PX, roomAbove(chipRow)) + 'px');
	}
	const somePopoverOpen = () =>
		ANCHORED_POPOVERS.some((id) => {
			const pop = byId(id);
			return !!(pop && !pop.hidden);
		});
	function watchPopovers() {
		const card = byId('hudVoice');
		if (!card) return;
		const reposition = () => {
			if (somePopoverOpen()) positionPopovers();
		};
		// Positioned the instant any of them is shown, whoever shows it (this file, plan-limit.js, composer-plus.js),
		// before the browser paints it.
		const shownWatcher = new MutationObserver(reposition);
		ANCHORED_POPOVERS.forEach((id) => {
			const pop = byId(id);
			if (pop) shownWatcher.observe(pop, { attributes: true, attributeFilter: ['hidden'] });
		});
		// And again when the card (a dropped file, wrapping text) or the window changes size while one is open.
		if (window.ResizeObserver) new ResizeObserver(reposition).observe(card);
		window.addEventListener('resize', reposition);
	}
	if (document.readyState === 'loading')
		document.addEventListener('DOMContentLoaded', watchPopovers);
	else watchPopovers();
	// POP_ANCHOR_END

	function closeUsage() {
		try {
			if (window.NaotaPlanLimit) window.NaotaPlanLimit.close();
		} catch (e) {}
	}
	function closePlusMenu() {
		try {
			if (window.NaotaComposerMenu) window.NaotaComposerMenu.close();
		} catch (e) {}
	}

	// Pick a model for the chat in front, from a click in the list or from the chat's `/model <name>` command.
	// The pick pins THIS chat only (any chat, an assistant's or Naota Core's included). It no longer rewrites the main
	// model: that used to move the picked card to the top of the Models page order ("cài đặt ưu tiên của các kênh model
	// không được tự ý đảo thứ tự") and to change every chat without a pin of its own.
	async function chooseModel(provider, model) {
		const chatId = openChatId();
		if (chatId) {
			chatPin = { provider: provider, model: model };
			pinFailed = false; // a fresh pin replaces a broken one
			pinChatId = chatId;
			// In an assistant's chat the server also stores the pick as that assistant's chat pin.
			if (agentChat && agentChat.slug !== 'naota-core') pinOrigin = 'window';
			await postChatModel(chatId, provider, model);
			announceCoreChange();
		} else {
			// No chat id yet: keep the pick; app.js calls claimPending(sid) when the first message mints the id, so
			// the new chat is born with this pin.
			chatPin = null;
			draftPin = { provider: provider, model: model };
		}
		await fetchSettings();
		await reloadRoute(); // the route too: picking a card clears its out-of-quota mark
		drawChips();
		// ...and the usage ring's red mark with it (server: _clear_pin_limit), so the ring reads its meters again now.
		try {
			if (window.NaotaPlanLimit) window.NaotaPlanLimit.refresh();
		} catch (e) {}
		// The new model may lock or unlock the slider.
		if (sheetShown() && sheetPanel === 'eff') mountSlider();
		else if (effortOpen()) {
			closeEffort();
			openEffort();
		}
	}

	async function modelIdsOf(provider) {
		let list;
		try {
			list = window.NaotaModelList
				? await window.NaotaModelList.models(provider.id)
				: provider.models;
		} catch (e) {
			list = provider.models;
		}
		const idOf = (m) => (typeof m === 'string' ? m : (m && (m.id || m.name)) || '');
		return (list || []).map(idOf).filter(Boolean);
	}

	// `/model <name>` searches the models of CONNECTED providers. An exact id wins outright; otherwise a partial
	// match is used only when it names exactly one model, since a guess between two providers would switch brains by
	// mistake. Answers {kind: "one"|"many"|"none", prov, model, label | ds}.
	async function findModel(query) {
		const wanted = String(query || '')
			.trim()
			.toLowerCase();
		if (!wanted) return { kind: 'none' };
		const connected = settings.providers.filter((p) => p.configured);
		const perProvider = await Promise.all(
			connected.map(async (p) => ({ p: p, ids: await modelIdsOf(p) })),
		);
		const exact = [];
		const partial = [];
		perProvider.forEach(({ p, ids }) => {
			ids.forEach((id) => {
				const lower = id.toLowerCase();
				const hit = { prov: p.id, model: id, label: p.label };
				if (lower === wanted) exact.push(hit);
				else if (lower.includes(wanted)) partial.push(hit);
			});
		});
		const hits = exact.length ? exact : partial;
		if (hits.length === 1) {
			return { kind: 'one', prov: hits[0].prov, model: hits[0].model, label: hits[0].label };
		}
		if (hits.length > 1) {
			const ds = hits.slice(0, 6).map((h) => providerFirstWord(h.label) + ' ' + h.model);
			return { kind: 'many', ds: ds };
		}
		return { kind: 'none' };
	}

	// Back to following: drop this chat's pin. An assistant's chat then reads its meta again, which names the model
	// in the assistant's settings.
	async function followDefault() {
		const chatId = openChatId();
		if (chatId) await postChatModel(chatId, '', '');
		announceCoreChange();
		chatPin = null;
		pinFailed = false;
		pinQuotaUntil = 0;
		draftPin = null;
		pinOrigin = '';
		await fetchSettings();
		await fetchChatPin();
		drawChips();
		closeModelList();
	}

	// Phone: every chip opens the sheet on its own panel; only the dimmed area or X closes it. Returns true when the
	// click was fully handled here.
	function sheetClick(e) {
		const isUp = sheetShown();
		const chip = e.target.closest('#mbOpen, #effBtn, #limitBtn');
		if (chip) {
			if (isUp) hideSheet();
			else showSheet(SHEET_PANELS[SHEET_TRIGGERS.indexOf(chip.id)] || 'model');
			return true;
		}
		if (!isUp) return true;
		if (e.target.closest('#cpSheetClose') || !e.target.closest('#cpSheetCard')) {
			hideSheet();
			return true;
		}
		return !e.target.closest('#mbPop');
	}
	// Computer: the chips toggle their popovers and a click elsewhere closes them. True when handled here.
	function popoverClick(e) {
		const t = e.target;
		if (t.closest('#mbOpen')) {
			if (modelListOpen()) closeModelList();
			else openModelList();
			return true;
		}
		if (t.closest('#effBtn')) {
			if (effortOpen()) closeEffort();
			else openEffort();
			return true;
		}
		if (effortOpen() && !t.closest('#effPop')) closeEffort();
		if (t.closest('#mbPop') || t.closest('#mbOpen')) return false;
		if (modelListOpen()) closeModelList();
		return true;
	}

	document.addEventListener('click', async (e) => {
		const handled = usesSheet() || sheetShown() ? sheetClick(e) : popoverClick(e);
		if (handled) return;

		const link = e.target.closest('[data-goto]');
		if (link) {
			closeModelList();
			try {
				if (window.Alpine) Alpine.store('nav').go(link.dataset.goto);
			} catch (er) {}
			return;
		}
		if (e.target.closest('.mb-follow')) {
			await followDefault();
			return;
		}
		const row = e.target.closest('.mb-item');
		if (row) {
			await chooseModel(row.dataset.prov, row.dataset.model);
			closeModelList();
			return;
		}
		// Clicking the open provider's name again folds it: OpenRouter lists 300+ models, and without folding you
		// would scroll through all of them to reach another provider.
		const header = e.target.closest('.mb-prov');
		const pid = header && header.dataset.prov;
		if (pid) {
			openProvider = openProvider === pid ? '' : pid;
			drawModelList();
		}
	});

	document.addEventListener('keydown', (e) => {
		if (e.key !== 'Escape') return;
		if (sheetShown()) {
			const trigger = triggerOf(sheetPanel);
			hideSheet();
			if (trigger) trigger.focus();
			return;
		}
		if (modelListOpen()) closeModelList();
		if (effortOpen()) {
			closeEffort();
			const button = byId('effBtn');
			if (button) button.focus();
		}
	});

	window.initModelBar = async function () {
		await fetchSettings();
		await fetchChatPin();
		drawChips();
		// Warm up the current provider's list while idle, so the first click on the chip opens it at once.
		try {
			const pid = settings.main.provider;
			if (pid && window.NaotaModelList) window.NaotaModelList.models(pid);
		} catch (e) {}
	};

	window.NaotaModelBar = {
		// app.js calls this the moment the first message mints the chat id: the model and Effort picked while the box
		// was empty go to the new chat, so no later change of the main model can override them.
		claimPending: function (sid) {
			if (!sid || !(draftPin || draftEffort)) return;
			if (draftPin) {
				chatPin = draftPin;
				pinChatId = sid;
				postChatModel(sid, draftPin.provider, draftPin.model);
				draftPin = null;
			}
			if (draftEffort) {
				chatEffort = draftEffort;
				postChatEffort(sid, draftEffort);
				draftEffort = null;
			}
			drawChips();
		},
		// The chat's `/model` command (chat-lenh.js): open the list, switch by name, or tell the current model.
		// false means the model bar is hidden, so the caller states the current model itself.
		open: function () {
			if (!byId('mbPop')) return false;
			openModelList();
			return true;
		},
		chon: async function (query) {
			const found = await findModel(query);
			if (found.kind !== 'one') return found;
			await chooseModel(found.prov, found.model);
			return { kind: 'one', label: providerFirstWord(found.label), model: found.model };
		},
		fastNote: fastNote,
		prettyModel: prettyModel,
		// app.js passes each turn's "route" frame: the chip follows the model really answering without a reload or
		// an engine restart. Returns the line to add to the chat, or "".
		noteRoute: function (sid, frame) {
			if (!sid || !frame || !frame.provider) return '';
			const line = routeNotice(sid, frame);
			if (sid === openChatId()) {
				applyRoute(frame);
				drawChips();
				if (modelListOpen()) drawModelList();
			}
			return line;
		},
		closeAll: function () {
			closeModelList();
			closeEffort();
			closePlusMenu();
		},
		// plan-limit.js asks this: while the chips open the phone sheet, the ring must not open a popover of its own.
		sheetOwns: function () {
			return usesSheet() || sheetShown();
		},
		hienTai: function () {
			const current = displayedModel();
			const provider = findProvider(current.provider);
			return {
				label: provider ? providerFirstWord(provider.label) : current.provider,
				model: current.model || '',
			};
		},
		// app.js calls this on every send. The server stamps the running model onto the chat on its first turn, so the
		// chip switches to "pinned" right away; waiting for the next chat switch would let a main-model change on the
		// Models page make the chip wrong meanwhile.
		noteStamped: function (sid) {
			if (!sid) return;
			if (chatPin && pinChatId === sid) return;
			// A Naota Core chat is never stamped: it runs on Naota Core's pin, or on the main model while it has none
			// (server `_chat_provider_for_session`). Drawing the main model as pinned made an unpinned Core chat look
			// pinned, then seem to "change" when the main model did.
			if (inCoreChat() && pinChatId === sid) return;
			if (draftPin) return; // claimPending pins what was picked before the first message
			chatPin = { provider: settings.main.provider, model: settings.main.model };
			pinFailed = false;
			pinChatId = sid;
			drawChips();
		},
	};

	// Another chat was opened, a new one started or one deleted: read that chat's pin and redraw.
	window.addEventListener('naota:sessions-changed', async () => {
		await fetchChatPin();
		drawChips();
	});
	// The Models page switched Fast mode from a card's Effort sheet: the composer's bolt follows at once.
	window.addEventListener('naota:fast-changed', (e) => {
		settings.fast = !!(e.detail && e.detail.on);
		drawFastMark();
	});
	// The Core card pinned or unpinned Naota Core: an open Core chat redraws its chip.
	window.addEventListener(CORE_EVENT, async (e) => {
		if ((e.detail || {}).from === 'chat' || !inCoreChat()) return;
		await fetchChatPin();
		drawChips();
	});
	// The dictionary arrived (it loads asynchronously, usually after the chip was drawn) or the language changed:
	// redraw the chip, and the list too when it is open.
	window.addEventListener('naota:i18n', () => {
		drawChips();
		if (modelListOpen()) drawModelList();
	});

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', () => window.initModelBar());
	} else {
		window.initModelBar();
	}
})();
