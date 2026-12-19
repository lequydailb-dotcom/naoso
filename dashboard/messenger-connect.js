/* The Meta card (Facebook Page, Messenger, Instagram, Threads) on the Connections page.

   Main path: the owner gives App ID and secret, Facebook login opens in a new tab, and the card
   polls /messenger/oauth/result (COOP blocks postMessage), then /messenger/oauth/finish connects
   the ticked Pages. Pasting a token by hand is folded under it. The server never returns a token;
   secret fields are cleared after submit. HTML builders are pure so node can test them. */
(function () {
	'use strict';

	// Secret boxes are masked text rather than type=password (see [data-secret] in style.css).
	var MASKED_INPUT =
		'type="text" data-secret autocomplete="off" autocapitalize="off" spellcheck="false"';
	var PLAIN_INPUT_TAIL = ' autocomplete="off" spellcheck="false"';

	function hasWindow() {
		return typeof window !== 'undefined';
	}

	function say(key, vars) {
		var text = hasWindow() && window.t ? window.t(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
			return Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : whole;
		});
	}

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(t) {
		return String(t == null ? '' : t).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}

	// glyph() needs window.ic set, icon() needs it callable.
	function glyph(name) {
		return hasWindow() && window.ic ? window.ic(name) : '';
	}
	function icon(name) {
		return hasWindow() && typeof window.ic === 'function' ? window.ic(name) : '';
	}

	function channelIcons() {
		return hasWindow() && window.Icons;
	}

	// A channel logo from window.Icons, or `fallback` when the icon set is not there.
	function channelLogo(channel, size, fallback) {
		var icons = channelIcons();
		return icons && icons.kenh ? icons.kenh(channel, { size: size }) : fallback;
	}

	function infoBtn() {
		var info = hasWindow() && window.NaotaInfo;
		return info ? info.btn(say('info.more')) : '';
	}
	function infoPanel(html) {
		var info = hasWindow() && window.NaotaInfo;
		return info ? info.body(html) : '<div class="info-body">' + html + '</div>';
	}

	function currentBrain() {
		try {
			return (window.currentBrainPath && window.currentBrainPath()) || '';
		} catch (e) {
			return '';
		}
	}

	// Each built-in card writes its own data-* count on #connCount; the heading sums them.
	function addToConnCount(key, n) {
		var counter = document.getElementById('connCount');
		if (!counter) return 0;
		counter.setAttribute('data-' + key, String(n));
		var sum = Array.prototype.reduce.call(
			counter.attributes,
			function (acc, attr) {
				return attr.name.indexOf('data-') === 0 ? acc + (parseInt(attr.value, 10) || 0) : acc;
			},
			0,
		);
		counter.textContent = say('cs.cn_account_n', { so: sum });
		return sum;
	}

	// Guides live on GitHub: docs/ for the Vietnamese interface, docs/en/ for every other language.
	var GUIDE_FILES = {
		full: ['31-messenger.md', '31-messenger.md'],
		steps: ['31-messenger-tung-buoc.md', '31-messenger-step-by-step.md'],
	};
	function guideUrl(which) {
		var vietnamese = hasWindow() && window.NaotaI18n && window.NaotaI18n.lang() === 'vi';
		var files = GUIDE_FILES[which];
		var page = vietnamese ? files[0] : 'en/' + files[1];
		return 'https://github.com/vuongtex/naota/blob/main/docs/' + page;
	}
	function setupGuideLink(which, key) {
		return (
			'<a class="msc-guide" href="' +
			escapeHtml(guideUrl(which)) +
			'" target="_blank" rel="noopener">' +
			escapeHtml(say(key)) +
			' ↗</a>'
		);
	}

	// Small HTML pieces shared by the builders below

	function note(text) {
		return '<div class="lv-note">' + escapeHtml(text) + '</div>';
	}
	function metaLine(text) {
		return '<div class="lv-meta">' + escapeHtml(text) + '</div>';
	}
	function chip(text) {
		return '<span class="cb-st-chip">' + escapeHtml(text) + '</span>';
	}
	function slot() {
		return '<div class="msc-slot"></div>';
	}
	// A bold heading row, with whatever goes after the title (info button, guide link).
	function headRow(text, after) {
		return '<div class="msc-form-head"><b>' + escapeHtml(text) + '</b>' + (after || '') + '</div>';
	}
	function plainLabel(key) {
		return '<label>' + escapeHtml(say(key)) + '</label>';
	}
	// A label with its (i) button, then the folded explanation under it.
	function explainedLabel(key, howKey) {
		return (
			'<label>' + escapeHtml(say(key)) + infoBtn() + '</label>' + infoPanel(escapeHtml(say(howKey)))
		);
	}
	function fieldBox(extraClass, inner) {
		return (
			'<div class="si-field msc-field' +
			(extraClass ? ' ' + extraClass : '') +
			'">' +
			inner +
			'</div>'
		);
	}
	function option(value, selected, text) {
		return (
			'<option value="' + value + '"' + (selected ? ' selected' : '') + '>' + text + '</option>'
		);
	}
	// A yes / no picker whose value is "1" or "0".
	function onOffSelect(cls, attr, on, onKey, offKey) {
		return (
			'<select class="js-input ' +
			cls +
			'" ' +
			attr +
			'="1">' +
			option('1', on, escapeHtml(say(onKey))) +
			option('0', !on, escapeHtml(say(offKey))) +
			'</select>'
		);
	}
	function textInput(attr, name, type, placeholder) {
		var kind = type === 'password' ? MASKED_INPUT : 'type="' + type + '"' + PLAIN_INPUT_TAIL;
		return (
			'<input class="js-input" ' +
			attr +
			'="' +
			name +
			'" ' +
			kind +
			(placeholder ? ' placeholder="' + escapeHtml(placeholder) + '"' : '') +
			'>'
		);
	}
	// The row under a form: main button, anything between, then the status line.
	function submitRow(attr, name, disabled, label, between, statusName) {
		return (
			'<div class="lv-form-act"><button class="s-btn" type="button" ' +
			attr +
			'="' +
			name +
			'"' +
			(disabled ? ' disabled' : '') +
			'>' +
			escapeHtml(label) +
			'</button>' +
			(between || '') +
			'<span class="lv-msg" role="status" ' +
			attr +
			'="' +
			statusName +
			'"></span></div>'
		);
	}
	function tickBox(attr, key, howKey) {
		return (
			'<label class="msc-ig-tick"><input type="checkbox" ' +
			attr +
			'="1"> ' +
			escapeHtml(say(key)) +
			'</label>' +
			infoBtn() +
			infoPanel(escapeHtml(say(howKey)))
		);
	}

	// Server checklist: ok true green, false red, null a non-blocking warning.
	function rowState(ok) {
		if (ok === true) return { cls: 'ok', mark: 'check' };
		if (ok === false) return { cls: 'bad', mark: 'x' };
		return { cls: 'warn', mark: 'triangle-alert' };
	}
	function checklistRow(item) {
		var state = rowState(item.ok);
		var detail = item.detail
			? ' <span class="msc-row-detail">' + escapeHtml(item.detail) + '</span>'
			: '';
		var fix =
			item.ok !== true && item.fix
				? '<div class="msc-row-fix">' + escapeHtml(item.fix) + '</div>'
				: '';
		return (
			'<div class="msc-row ' +
			state.cls +
			'"><span class="msc-mark">' +
			icon(state.mark) +
			'</span>' +
			'<div class="msc-row-main"><div class="msc-row-label">' +
			escapeHtml(item.label) +
			detail +
			'</div>' +
			fix +
			'</div></div>'
		);
	}
	function checklistHtml(chk) {
		var rows = chk && chk.items;
		if (!rows || !rows.length) return '';
		return '<div class="msc-checks">' + rows.map(checklistRow).join('') + '</div>';
	}

	function summaryHtml(chk) {
		if (!chk || !chk.items) return '';
		var failing = chk.items.filter(function (item) {
			return item.ok === false;
		}).length;
		var text = failing ? say('msc.sum_bad', { n: failing }) : say('msc.sum_ok');
		return '<div class="msc-sum ' + (failing ? 'bad' : 'ok') + '">' + escapeHtml(text) + '</div>';
	}

	function repairErrorsHtml(r) {
		var errors = r.repair_errors;
		if (!errors || !errors.length) return '';
		return '<div class="lv-note">' + errors.map(escapeHtml).join('<br>') + '</div>';
	}
	function checkReport(chk) {
		return summaryHtml(chk) + checklistHtml(chk);
	}

	// Apps covered by one Meta connection (WhatsApp has its own channel). false = faded.
	var META_APPS = [
		{ app: 'facebook', live: true },
		{ app: 'messenger', live: true },
		{ app: 'instagram', live: true },
		{ app: 'threads', live: true },
	];
	function appsHtml(size) {
		var icons = channelIcons();
		if (!icons || !icons.kenh) return '';
		var badges = META_APPS.map(function (entry) {
			var name = icons.kenhNhan ? icons.kenhNhan(entry.app) : entry.app;
			var title = entry.live ? name : say('msc.app_soon', { app: name });
			return (
				'<span class="msc-app' +
				(entry.live ? '' : ' soon') +
				'" title="' +
				escapeHtml(title) +
				'">' +
				icons.kenh(entry.app, { size: size || '18px' }) +
				'</span>'
			);
		});
		return '<span class="msc-apps">' + badges.join('') + '</span>';
	}

	// The Meta mark rather than the Messenger bubble: the card covers messages, comments and posts.
	function facebookMark(size) {
		return channelLogo('meta', size, glyph('message-circle'));
	}
	function facebookPageMark(size) {
		return channelLogo('facebook', size, glyph('message-circle'));
	}

	function botsText(a) {
		var bots = a.bots || [];
		if (!bots.length) return escapeHtml(say('msc.no_bot'));
		return bots
			.map(function (bot) {
				return (
					escapeHtml(bot.name) + (bot.enabled ? '' : ' (' + escapeHtml(say('msc.bot_off')) + ')')
				);
			})
			.join(', ');
	}

	// A card action as an icon button; its name stays in title and aria-label.
	function cardActionButton(act, key, iconName, cls) {
		var label = escapeHtml(say(key));
		return (
			'<button class="s-btn-ghost msc-ib' +
			(cls ? ' ' + cls : '') +
			'" type="button" data-act="' +
			act +
			'" title="' +
			label +
			'" aria-label="' +
			label +
			'">' +
			icon(iconName) +
			'</button>'
		);
	}
	function actionsRow(buttons) {
		return '<div class="lv-actions msc-acts">' + buttons.join('') + '</div>';
	}

	function accountCard(cls, id, logoHtml, name, body) {
		return (
			'<div class="lv-card ' +
			cls +
			'" data-id="' +
			escapeHtml(id) +
			'">' +
			'<div class="lv-top"><div class="lv-name"><span class="lv-ic">' +
			logoHtml +
			'</span><b>' +
			escapeHtml(name) +
			'</b></div></div>' +
			body +
			slot() +
			'</div>'
		);
	}

	function accountHtml(a) {
		var ids =
			'Page ID ' + escapeHtml(a.page_id) + (a.app_id ? ' · App ID ' + escapeHtml(a.app_id) : '');
		var body =
			'<div class="lv-meta">' +
			ids +
			' · ' +
			escapeHtml(say('msc.bots')) +
			': ' +
			botsText(a) +
			'</div>' +
			fieldBox(
				'msc-cmt-row',
				explainedLabel('msc.cmt_label', 'msc.cmt_how') +
					commentSelect(a.comments || 'inbox', 'data-act-mode'),
			) +
			privateReplyRow(a) +
			igRowHtml(a.instagram || {}) +
			actionsRow([
				cardActionButton('check', 'msc.check', 'circle-check'),
				cardActionButton('repair', 'msc.repair', 'wrench'),
				cardActionButton('renew', 'msc.renew', 'key-round'),
				cardActionButton('remove', 'msc.remove', 'unplug', 'msc-del'),
			]);
		return accountCard(
			'msc-acc',
			a.id,
			facebookPageMark('20px'),
			a.page_name || a.label || a.page_id,
			body,
		);
	}

	// One private message to a commenter; shown only while the bot answers comments.
	function privateReplyRow(a) {
		if ((a.comments || 'inbox') !== 'reply') return '';
		var select = onOffSelect('msc-pr', 'data-act-pr', !!a.private_reply, 'msc.pr_on', 'msc.pr_off');
		return fieldBox('msc-pr-row', explainedLabel('msc.pr_label', 'msc.pr_how') + select);
	}

	// The Page's Instagram: an on / off picker when one is linked, otherwise how to link it.
	function igRowHtml(ig) {
		var linked = ig.id;
		var igLogo = channelLogo('instagram', '18px', '');
		if (!linked) {
			return (
				'<div class="lv-meta msc-ig-none">' +
				igLogo +
				' ' +
				escapeHtml(say('msc.ig_none')) +
				infoBtn() +
				'</div>' +
				infoPanel(escapeHtml(say('msc.ig_none_how')))
			);
		}
		var handle = ig.username ? '@' + escapeHtml(ig.username) : escapeHtml(linked);
		var label = '<label>' + igLogo + ' Instagram ' + handle + '</label>';
		return fieldBox(
			'msc-ig-row',
			label + onOffSelect('msc-ig', 'data-act-ig', ig.on, 'msc.ig_on', 'msc.ig_off'),
		);
	}

	// Keys written out in full so the i18n test can find each one.
	var FORM_FIELD_LABELS = {
		page_id: ['msc.f_page_id', 'msc.f_page_id_how'],
		app_id: ['msc.f_app_id', 'msc.f_app_id_how'],
		app_secret: ['msc.f_app_secret', 'msc.f_app_secret_how'],
		token: ['msc.f_token', 'msc.f_token_how'],
	};
	function field(key, type, placeholder) {
		var keys = FORM_FIELD_LABELS[key];
		return fieldBox(
			'',
			explainedLabel(keys[0], keys[1]) + textInput('data-f', key, type, placeholder),
		);
	}

	// How a Page's comments are handled; keys written out in full for the i18n test.
	var CMT_TEXT = { off: 'msc.cmt_off', inbox: 'msc.cmt_inbox', reply: 'msc.cmt_reply' };
	var CMT_ORDER = ['inbox', 'reply', 'off'];
	function commentSelect(value, attr) {
		var options = CMT_ORDER.map(function (mode) {
			return option(mode, mode === value, escapeHtml(say(CMT_TEXT[mode])));
		});
		return '<select class="js-input msc-cmt" ' + attr + '="1">' + options.join('') + '</select>';
	}

	// A value the owner pastes into the Meta app, with a Copy button beside it.
	function copyableRow(labelKey, howKey, value) {
		var shown = escapeHtml(value || '');
		return fieldBox(
			'msc-copy',
			explainedLabel(labelKey, howKey) +
				'<div class="msc-copy-row"><input class="js-input" type="text" readonly value="' +
				shown +
				'">' +
				'<button class="s-btn-ghost" type="button" data-copy="' +
				shown +
				'">' +
				escapeHtml(say('msc.copy')) +
				'</button></div>',
		);
	}

	// Apps whose secret the server kept: a chip fills the App ID, no secret needed again.
	function savedAppChip(app) {
		var pages = (app.pages || []).filter(Boolean).join(', ');
		return (
			'<button class="conn-chip" type="button" data-f-app="' +
			escapeHtml(app.app_id) +
			'" title="' +
			escapeHtml(pages) +
			'">' +
			'App ' +
			escapeHtml(app.app_id) +
			(pages ? ' · ' + escapeHtml(pages) : '') +
			'</button>'
		);
	}
	function rememberedAppsHtml(apps) {
		if (!apps || !apps.length) return '';
		return (
			'<div class="msc-saved"><div class="lv-meta">' +
			escapeHtml(say('msc.saved_apps')) +
			infoBtn() +
			'</div>' +
			infoPanel(escapeHtml(say('msc.saved_apps_how'))) +
			'<div class="conn-accounts">' +
			apps.map(savedAppChip).join('') +
			'</div></div>'
		);
	}
	function findSavedApp(apps, appId) {
		if (!appId) return false;
		return (apps || []).some(function (app) {
			return app.app_id === appId;
		});
	}

	// Login half of the form.
	function loginPartHtml(setup, noHttps) {
		var warning = noHttps
			? '<div class="msc-warn">' +
				escapeHtml(say('msc.need_https')) +
				infoBtn() +
				'</div>' +
				infoPanel(escapeHtml(say('msc.need_https_how')))
			: '';
		var cancel =
			'<button class="s-btn-ghost" type="button" data-f="cancel">' +
			escapeHtml(say('msc.cancel')) +
			'</button>';
		return (
			headRow(say('msc.form_head'), infoBtn() + setupGuideLink('full', 'msc.guide')) +
			infoPanel(escapeHtml(say('msc.form_how_login'))) +
			warning +
			copyableRow('msc.redirect', 'msc.redirect_how', setup && setup.oauth_redirect) +
			copyableRow('msc.privacy', 'msc.privacy_how', setup && setup.privacy_url) +
			// Webhook address and verify token, for setting it by hand when auto-registration fails.
			copyableRow('msc.webhook', 'msc.webhook_how', setup && setup.webhook_url) +
			copyableRow('msc.verify', 'msc.verify_how', setup && setup.verify_token) +
			rememberedAppsHtml(setup && setup.apps) +
			'<div class="msc-grid">' +
			field('app_id', 'text', '987654321098765') +
			field('app_secret', 'password', '') +
			'</div>' +
			fieldBox(
				'',
				explainedLabel('msc.cmt_label', 'msc.cmt_how') + commentSelect('inbox', 'data-f-cmt'),
			) +
			// Opt-in only: a Meta app without that use case refuses the whole login.
			tickBox('data-f-ig', 'msc.ig_tick', 'msc.ig_tick_how') +
			'<div>' +
			tickBox('data-f-insights', 'msc.insights_tick', 'msc.insights_tick_how') +
			'</div>' +
			submitRow('data-f', 'login', noHttps, say('msc.login'), cancel, 'login-msg') +
			'<div class="msc-pick"></div>'
		);
	}

	// The older paste-a-token flow, folded so the login reads as the obvious path.
	function manualPartHtml(preset, noHttps) {
		var labelValue = escapeHtml((preset && preset.label) || '');
		return (
			'<button class="s-btn-ghost msc-manual-toggle" type="button" data-f="manual">' +
			escapeHtml(say('msc.manual')) +
			'</button>' +
			'<div class="msc-manual" hidden>' +
			headRow(say('msc.manual_head'), infoBtn() + setupGuideLink('steps', 'msc.guide_steps')) +
			infoPanel(escapeHtml(say('msc.form_how'))) +
			'<div class="msc-grid">' +
			field('page_id', 'text', '123456789012345') +
			field('token', 'password', 'EAA...') +
			'</div>' +
			fieldBox(
				'',
				plainLabel('msc.f_label') +
					'<input class="js-input" data-f="label" type="text" autocomplete="off" value="' +
					labelValue +
					'">',
			) +
			submitRow('data-f', 'go', noHttps, say('msc.connect'), '', 'go-msg') +
			'</div>'
		);
	}

	function formHtml(setup, preset) {
		var noHttps = !(setup && setup.https);
		return (
			'<div class="msc-form">' +
			loginPartHtml(setup, noHttps) +
			manualPartHtml(preset, noHttps) +
			slot() +
			'</div>'
		);
	}

	// Pages Facebook returned. Ones already here come back unticked and tagged; if all are,
	// say how to pick more.
	function pickRow(page) {
		var picture = page.picture
			? '<img class="msc-pick-pic" alt="" src="' + escapeHtml(page.picture) + '">'
			: '<span class="msc-pick-pic">' + facebookMark('20px') + '</span>';
		return (
			'<label class="msc-pick-row"><input type="checkbox" data-page="' +
			escapeHtml(page.id) +
			'"' +
			(page.connected ? '' : ' checked') +
			'>' +
			picture +
			'<span class="msc-pick-name"><b>' +
			escapeHtml(page.name || page.id) +
			'</b>' +
			(page.connected ? ' ' + chip(say('msc.pick_connected')) : '') +
			'<span class="lv-meta">Page ID ' +
			escapeHtml(page.id) +
			(page.ig_username ? ' · Instagram @' + escapeHtml(page.ig_username) : '') +
			'</span></span></label>'
		);
	}
	function pickHtml(pages) {
		if (!pages || !pages.length) return '';
		var allKnown = pages.every(function (page) {
			return page.connected;
		});
		return (
			'<div class="msc-pick-list">' +
			headRow(say('msc.pick_head', { n: pages.length })) +
			(allKnown ? note(say('msc.pick_all_old')) : '') +
			pages.map(pickRow).join('') +
			submitRow('data-f', 'finish', false, say('msc.finish'), '', 'finish-msg') +
			'</div>'
		);
	}

	// After finishing: one block per Page with its checklist, or the reason it failed.
	function resultsHtml(results) {
		return (results || [])
			.map(function (r) {
				var body = r.ok
					? checkReport(r.check) + repairErrorsHtml(r)
					: note(r.error || say('msc.err_net'));
				return '<div class="msc-result">' + headRow(r.page_name || r.page_id) + body + '</div>';
			})
			.join('');
	}

	async function request(url, body) {
		var init =
			body === undefined
				? undefined
				: {
						method: 'POST',
						headers: { 'Content-Type': 'application/json' },
						body: JSON.stringify(body),
					};
		try {
			var response = await fetch(url, init);
			return await response.json();
		} catch (e) {
			return { ok: false, error: say('msc.err_net') };
		}
	}

	// Card in the "Available" grid; `category` keeps the catalog filter working.
	function catCard(category) {
		return (
			'<div class="cat-card msc-cat" data-cat="' +
			escapeHtml(category || '') +
			'">' +
			'<div class="cat-ico">' +
			facebookMark('28px') +
			'</div>' +
			'<div class="cat-name">' +
			escapeHtml(say('msc.head')) +
			' <span class="prov-kind">' +
			escapeHtml(say('msc.badge')) +
			'</span>' +
			infoBtn() +
			'</div>' +
			appsHtml('18px') +
			'<div class="cat-desc j-clamp2">' +
			escapeHtml(say('msc.card_desc')) +
			'</div>' +
			infoPanel(escapeHtml(say('msc.intro'))) +
			'<div class="msc-cat-act"><button class="gcard-btn" type="button" data-msc-open="1">' +
			escapeHtml(say('msc.add')) +
			'</button>' +
			'<button class="gcard-btn ghost" type="button" data-th-open="1">' +
			escapeHtml(say('th.add')) +
			'</button></div></div>'
		);
	}

	// Threads: its own login on threads.net with its own app; replies arrive by webhook.
	var THREADS_COPY_ROWS = [
		{ label: 'th.redirect', how: 'th.redirect_how', from: 'redirect_url' },
		{ label: 'th.uninstall', how: 'th.uninstall_how', from: 'uninstall_url' },
		{ label: 'th.delete', how: 'th.delete_how', from: 'delete_url' },
		{ label: 'th.webhook', how: 'th.webhook_how', from: 'webhook_url' },
		{ label: 'th.verify', how: 'th.verify_how', from: 'verify_token' },
	];

	function thFormHtml(ts) {
		var noHttps = !(ts && ts.https);
		var copies = THREADS_COPY_ROWS.map(function (row) {
			return copyableRow(row.label, row.how, ts && ts[row.from]);
		});
		return (
			'<div class="msc-form th-form">' +
			headRow(say('th.form_head'), infoBtn()) +
			infoPanel(escapeHtml(say('th.form_how'))) +
			(noHttps ? '<div class="msc-warn">' + escapeHtml(say('msc.need_https')) + '</div>' : '') +
			copies.join('') +
			'<div class="msc-grid">' +
			fieldBox(
				'',
				explainedLabel('th.f_app_id', 'th.f_app_id_how') + textInput('data-th', 'app_id', 'text'),
			) +
			fieldBox('', plainLabel('th.f_app_secret') + textInput('data-th', 'app_secret', 'password')) +
			'</div>' +
			fieldBox(
				'',
				explainedLabel('th.cmt_label', 'th.cmt_how') + commentSelect('inbox', 'data-th-cmt'),
			) +
			submitRow('data-th', 'login', noHttps, say('th.login'), '', 'msg') +
			slot() +
			'</div>'
		);
	}

	function thAccHtml(a) {
		var body =
			'<div class="lv-meta">Threads · ' +
			escapeHtml(say('msc.bots')) +
			': ' +
			botsText(a) +
			'</div>' +
			fieldBox(
				'',
				plainLabel('th.cmt_label') + commentSelect(a.comments || 'inbox', 'data-th-mode'),
			) +
			actionsRow([
				cardActionButton('th_check', 'msc.check', 'circle-check'),
				cardActionButton('th_renew', 'th.relogin', 'refresh-cw'),
				cardActionButton('remove', 'msc.remove', 'unplug', 'msc-del'),
			]);
		var name = a.username ? '@' + a.username : a.label || a.user_id;
		return accountCard('msc-acc th-acc', a.id, channelLogo('threads', '20px', ''), name, body);
	}

	// Connected Pages and Threads accounts as one card; empty while nothing is connected.
	function groupHtml(accounts, threads) {
		var pageCount = (accounts || []).length;
		var threadsCount = (threads || []).length;
		if (!pageCount && !threadsCount) return '';
		var chips =
			(pageCount ? chip(say('msc.pages_n', { n: pageCount })) : '') +
			(threadsCount ? chip(say('th.n', { n: threadsCount })) : '');
		return (
			'<div class="prov-card conn-card msc-group">' +
			'<div class="prov-head"><span class="conn-ico">' +
			facebookMark('24px') +
			'</span>' +
			'<div class="prov-info"><div class="prov-name">' +
			escapeHtml(say('msc.head')) +
			infoBtn() +
			'</div>' +
			appsHtml('16px') +
			'<div class="prov-status j-clamp2">' +
			escapeHtml(say('msc.card_desc')) +
			'</div>' +
			infoPanel(escapeHtml(say('msc.intro'))) +
			'</div></div>' +
			'<button type="button" class="cb-st msc-more" data-msc-pages aria-haspopup="dialog"><span class="cb-st-chips">' +
			chips +
			'</span>' +
			'<span class="cb-st-more">' +
			escapeHtml(say('msc.view')) +
			' ' +
			icon('chevron-right') +
			'</span></button>' +
			'<div class="conn-accounts"><button class="conn-chip add" type="button" data-msc-open="1">＋ ' +
			escapeHtml(say('msc.add_more')) +
			'</button>' +
			'<button class="conn-chip add" type="button" data-th-open="1">＋ Threads</button></div></div>'
		);
	}

	// Last setup answers and the element the connected card lives in.
	var fbSetup = null;
	var threadsSetup = null;
	var mountEl = null;

	function connModal() {
		return hasWindow() && window.NaotaConnModal;
	}
	function fbAccounts() {
		return (fbSetup && fbSetup.accounts) || [];
	}
	function threadsAccounts() {
		return (threadsSetup && threadsSetup.accounts) || [];
	}

	function wait(ms) {
		return new Promise(function (resolve) {
			setTimeout(resolve, ms);
		});
	}

	function bindCopyButtons(root) {
		root.querySelectorAll('[data-copy]').forEach(function (button) {
			button.onclick = function () {
				var value = button.getAttribute('data-copy') || '';
				try {
					navigator.clipboard.writeText(value);
					button.textContent = say('msc.copied');
				} catch (e) {}
				setTimeout(function () {
					button.textContent = say('msc.copy');
				}, 1500);
			};
		});
	}

	// The login tab must open inside the click (popup blocking), blank until aimed.
	function openBlankTab() {
		try {
			return window.open('about:blank', '_blank');
		} catch (e) {
			return null;
		}
	}
	function closeTab(tab) {
		if (!tab) return;
		try {
			tab.close();
		} catch (e) {}
	}
	// Returns the tab, or null when it could not be pointed at the url.
	function sendTab(tab, url) {
		if (!tab) return null;
		try {
			tab.location.href = url;
			return tab;
		} catch (e) {
			return null;
		}
	}
	function waitingText(key, tab, url, linkKey) {
		var link = tab
			? ''
			: ' <a href="' +
				escapeHtml(url) +
				'" target="_blank" rel="noopener">' +
				escapeHtml(say(linkKey)) +
				'</a>';
		return escapeHtml(say(key)) + link;
	}

	var LOGIN_WINDOW_MS = 15 * 60 * 1000;
	// Poll `url` every 2 s while the form is open; null on timeout or when the form closed.
	async function pollLogin(form, url, stillWaiting) {
		var deadline = Date.now() + LOGIN_WINDOW_MS;
		while (Date.now() < deadline && form.isConnected) {
			await wait(2000);
			var answer = await request(url);
			if (!stillWaiting(answer)) return answer;
		}
		return null;
	}

	function inputValue(root, selector) {
		return (root.querySelector(selector).value || '').trim();
	}

	async function refreshCard() {
		var brainPath = currentBrain();
		var query = brainPath ? '?brain=' + encodeURIComponent(brainPath) : '';
		var answers = await Promise.all([
			request('/messenger/setup' + query),
			request('/threads/setup' + query),
		]);
		fbSetup = answers[0];
		threadsSetup = answers[1] && answers[1].ok ? answers[1] : { accounts: [] };
		if (!mountEl) return fbSetup;
		if (!fbSetup || !fbSetup.ok) {
			mountEl.innerHTML = note((fbSetup && fbSetup.error) || say('msc.err_net'));
			return fbSetup;
		}
		var pages = fbSetup.accounts || [];
		var threads = threadsSetup.accounts || [];
		mountEl.innerHTML = groupHtml(pages, threads);
		// Each account counts in the heading and hides the "nothing connected" line.
		var total = addToConnCount('fb', pages.length + threads.length);
		var emptyLine = document.querySelector('#connList > .mp-empty');
		if (emptyLine) emptyLine.hidden = total > 0;
		mountEl.querySelectorAll('[data-msc-open]').forEach(function (button) {
			button.onclick = function () {
				openForm(null);
			};
		});
		mountEl.querySelectorAll('[data-th-open]').forEach(function (button) {
			button.onclick = function () {
				openThreadsForm();
			};
		});
		var viewAll = mountEl.querySelector('[data-msc-pages]');
		if (viewAll) {
			viewAll.onclick = function () {
				openPages();
			};
		}
		return fbSetup;
	}

	async function openThreadsForm() {
		var modal = connModal();
		if (!modal) return;
		if (!threadsSetup) await refreshCard();
		var box = modal.open(
			modal.head(escapeHtml(say('th.dialog_head'))) +
				'<div class="conn-form">' +
				thFormHtml(threadsSetup || {}) +
				'</div>',
			640,
		);
		var form = box.querySelector('.th-form');
		bindCopyButtons(form);
		form.querySelector('[data-th="login"]').onclick = function () {
			startThreadsLogin(form);
		};
	}

	// Threads login, same blank-tab trick as Facebook, polled until the account is saved.
	async function startThreadsLogin(form) {
		var status = form.querySelector('[data-th="msg"]');
		var button = form.querySelector('[data-th="login"]');
		var appId = inputValue(form, '[data-th="app_id"]');
		var secret = inputValue(form, '[data-th="app_secret"]');
		if (!appId || !secret) {
			status.textContent = say('th.need_app');
			return;
		}
		var tab = openBlankTab();
		button.disabled = true;
		status.textContent = say('msc.working');
		var started = await request('/threads/oauth/start', {
			app_id: appId,
			app_secret: secret,
			brain: currentBrain(),
			comments: form.querySelector('[data-th-cmt]').value,
		});
		if (!started.ok) {
			button.disabled = false;
			status.textContent = started.error || say('msc.err_net');
			closeTab(tab);
			return;
		}
		form.querySelector('[data-th="app_secret"]').value = '';
		tab = sendTab(tab, started.url);
		status.innerHTML = waitingText('th.waiting', tab, started.url, 'th.open');
		var outcome = await pollLogin(
			form,
			'/threads/oauth/result?state=' + encodeURIComponent(started.state),
			function (st) {
				return !st || st.status === 'pending' || st.status === 'ready';
			},
		);
		button.disabled = false;
		if (!outcome) {
			if (form.isConnected) status.textContent = say('msc.expired');
			return;
		}
		if (outcome.status !== 'saved') {
			status.textContent = outcome.error || say('msc.err_net');
			return;
		}
		status.textContent = say('th.done', {
			user: (outcome.account && outcome.account.username) || '',
		});
		await refreshCard();
	}

	// A picker on an account card that saves itself on change and says how it went in the slot.
	function wireSetting(card, selector, url, bodyFor, savedKey) {
		var select = card.querySelector(selector);
		if (!select) return;
		select.onchange = async function () {
			var out = card.querySelector('.msc-slot');
			var r = await request(url, bodyFor(card.dataset.id, select.value));
			out.innerHTML = metaLine(r.ok ? say(savedKey) : r.error || say('msc.err_net'));
			if (r.ok) refreshCard();
		};
	}
	function switchBody(id, value) {
		return { account_id: id, on: value === '1' };
	}
	function modeBody(id, value) {
		return { account_id: id, mode: value };
	}

	function wireAccountCard(card) {
		card.querySelectorAll('[data-act]').forEach(function (button) {
			button.onclick = function () {
				runCardAction(card, card.dataset.id, button.dataset.act);
			};
		});
		wireSetting(card, '[data-act-ig]', '/messenger/instagram', switchBody, 'msc.ig_saved');
		wireSetting(card, '[data-act-pr]', '/messenger/private-reply', switchBody, 'msc.pr_saved');
		wireSetting(card, '[data-th-mode]', '/threads/comments', modeBody, 'msc.cmt_saved');
		wireSetting(card, '[data-act-mode]', '/messenger/comments', modeBody, 'msc.cmt_saved');
	}

	// Every connected account with Check / Repair / Renew, in the shared dialog.
	function openPages() {
		var modal = connModal();
		var pages = fbAccounts();
		var threads = threadsAccounts();
		if (!modal || (!pages.length && !threads.length)) return;
		var total = pages.length + threads.length;
		// Many Pages: a search box past four, kept outside the scrolling list.
		var placeholder = escapeHtml(say('msc.search_ph'));
		var search =
			total > 4
				? '<input type="search" class="mp-filter msc-q" autocomplete="off" spellcheck="false" placeholder="' +
					placeholder +
					'" aria-label="' +
					placeholder +
					'">'
				: '';
		var box = modal.open(
			modal.head(escapeHtml(say('msc.pages_head', { n: total }))) +
				search +
				'<div class="conn-form msc-list">' +
				pages.map(accountHtml).join('') +
				threads.map(thAccHtml).join('') +
				'<div class="lv-meta msc-none" hidden>' +
				escapeHtml(say('msc.search_none')) +
				'</div></div>',
			680,
		);
		wireSearch(box, pages.concat(threads));
		box.querySelectorAll('.msc-acc').forEach(wireAccountCard);
	}

	// Lowercase with the Vietnamese marks taken off, so "do choi" finds "Đồ Chơi".
	function fold(v) {
		var text = String(v == null ? '' : v);
		if (text.normalize) text = text.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		return text.replace(/[\u0110\u0111]/g, 'd').toLowerCase();
	}

	// Searchable text of a card: names, ids, linked Instagram and bots (not the whole card).
	function searchText(a) {
		var linkedIg = a.instagram || {};
		var botNames = (a.bots || [])
			.map(function (bot) {
				return bot.name;
			})
			.join(' ');
		var parts = [
			a.page_name,
			a.label,
			a.page_id,
			a.app_id,
			a.username,
			a.user_id,
			linkedIg.username,
			linkedIg.name,
			botNames,
		];
		return fold(parts.join(' '));
	}

	function wireSearch(m, list) {
		var box = m.querySelector('.msc-q');
		if (!box) return;
		var textById = {};
		list.forEach(function (a) {
			textById[a.id] = searchText(a);
		});
		var noMatch = m.querySelector('.msc-none');
		box.oninput = function () {
			var words = fold(box.value).split(/\s+/).filter(Boolean);
			var visible = 0;
			m.querySelectorAll('.msc-acc').forEach(function (card) {
				var text = textById[card.dataset.id] || '';
				var matches = words.every(function (word) {
					return text.indexOf(word) >= 0;
				});
				card.hidden = !matches;
				if (matches) visible++;
			});
			if (noMatch) noMatch.hidden = visible > 0;
		};
		// Mouse users get focus at once; on a phone the keyboard would cover the list.
		if (hasWindow() && window.matchMedia && window.matchMedia('(pointer: fine)').matches)
			box.focus();
	}

	// Facebook login: open the tab, aim it once the server checked the app, poll for Pages.
	async function login(form) {
		var status = form.querySelector('[data-f="login-msg"]');
		var button = form.querySelector('[data-f="login"]');
		var appId = inputValue(form, '[data-f="app_id"]');
		var secret = inputValue(form, '[data-f="app_secret"]');
		var canReuseSecret = findSavedApp(fbSetup && fbSetup.apps, appId);
		if (!appId || (!secret && !canReuseSecret)) {
			status.textContent = say('msc.need_app');
			return;
		}
		var tab = openBlankTab();
		button.disabled = true;
		status.textContent = say('msc.working');
		var igTick = form.querySelector('[data-f-ig]');
		var insightsTick = form.querySelector('[data-f-insights]');
		var started = await request('/messenger/oauth/start', {
			app_id: appId,
			app_secret: secret,
			brain: currentBrain(),
			instagram: !!(igTick && igTick.checked),
			insights: !!(insightsTick && insightsTick.checked),
		});
		if (!started.ok) {
			button.disabled = false;
			status.textContent = started.error || say('msc.err_net');
			closeTab(tab);
			return;
		}
		form.querySelector('[data-f="app_secret"]').value = '';
		tab = sendTab(tab, started.url);
		// An extra permission the Meta app lacks fails in Facebook's tab; explain it here too.
		var askedExtra = (igTick && igTick.checked) || (insightsTick && insightsTick.checked);
		status.innerHTML =
			waitingText('msc.waiting', tab, started.url, 'msc.open_fb') +
			(askedExtra ? '<br>' + escapeHtml(say('msc.waiting_scopes')) : '');
		var outcome = await pollLogin(
			form,
			'/messenger/oauth/result?state=' + encodeURIComponent(started.state),
			function (st) {
				return !st || st.status === 'pending';
			},
		);
		button.disabled = false;
		if (!outcome) {
			if (form.isConnected) status.textContent = say('msc.expired');
			return;
		}
		if (outcome.status !== 'ready') {
			status.textContent = outcome.error || say('msc.err_net');
			return;
		}
		status.textContent = say('msc.signed_in');
		var pickBox = form.querySelector('.msc-pick');
		pickBox.innerHTML = pickHtml(outcome.pages);
		var finishBtn = pickBox.querySelector('[data-f="finish"]');
		if (finishBtn) {
			finishBtn.onclick = function () {
				completeLogin(form, started.state);
			};
		}
	}

	async function completeLogin(form, state) {
		var pickBox = form.querySelector('.msc-pick');
		var status = pickBox.querySelector('[data-f="finish-msg"]');
		var chosen = [];
		pickBox.querySelectorAll('[data-page]').forEach(function (box) {
			if (box.checked) chosen.push(box.getAttribute('data-page'));
		});
		if (!chosen.length) {
			status.textContent = say('msc.pick_none');
			return;
		}
		var finishBtn = pickBox.querySelector('[data-f="finish"]');
		finishBtn.disabled = true;
		status.textContent = say('msc.working');
		var r = await request('/messenger/oauth/finish', {
			state: state,
			page_ids: chosen,
			comments: form.querySelector('[data-f-cmt]').value,
		});
		finishBtn.disabled = false;
		if (!r.results) {
			status.textContent = r.error || say('msc.err_net');
			return;
		}
		var connected = r.results.filter(function (x) {
			return x.ok;
		}).length;
		status.textContent = say('msc.finished', { n: connected, total: r.results.length });
		form.querySelector('.msc-slot').innerHTML = resultsHtml(r.results);
		refreshCard();
	}

	var MANUAL_FIELDS = ['page_id', 'app_id', 'app_secret', 'token', 'label'];

	// The paste-a-token connect, under the folded part of the form.
	async function connectByHand(form) {
		var values = {};
		MANUAL_FIELDS.forEach(function (name) {
			values[name] = inputValue(form, '[data-f="' + name + '"]');
		});
		values.brain = currentBrain();
		var status = form.querySelector('[data-f="go-msg"]');
		var button = form.querySelector('[data-f="go"]');
		button.disabled = true;
		status.textContent = say('msc.working');
		var r = await request('/messenger/connect', values);
		button.disabled = false;
		if (!r.ok) {
			status.textContent = r.error || say('msc.err_net');
			return;
		}
		// The secrets did their job; do not leave them sitting in the page.
		form.querySelector('[data-f="app_secret"]').value = '';
		form.querySelector('[data-f="token"]').value = '';
		status.textContent = say(r.updated ? 'msc.updated' : 'msc.saved');
		form.querySelector('.msc-slot').innerHTML = checkReport(r.check) + repairErrorsHtml(r);
		refreshCard();
	}

	// The form, in the same dialog every other service on this page opens.
	async function openForm(preset) {
		var modal = connModal();
		if (!modal) return;
		if (!fbSetup) await refreshCard();
		var box = modal.open(
			modal.head(escapeHtml(say('msc.dialog_head'))) +
				'<div class="conn-form">' +
				formHtml(fbSetup || {}, preset) +
				'</div>',
			640,
		);
		var form = box.querySelector('.msc-form');
		bindCopyButtons(form);
		var presetPage = preset && preset.page_id;
		if (presetPage) form.querySelector('[data-f="page_id"]').value = presetPage;
		var apps = (fbSetup && fbSetup.apps) || [];
		var appIdBox = form.querySelector('[data-f="app_id"]');
		var secretBox = form.querySelector('[data-f="app_secret"]');
		// For a saved app an empty App secret means "the one already kept"; the placeholder says so.
		function showSecretHint() {
			var reusable = findSavedApp(apps, (appIdBox.value || '').trim());
			secretBox.placeholder = reusable ? say('msc.secret_saved') : '';
		}
		appIdBox.value = (preset && preset.app_id) || (apps[0] && apps[0].app_id) || '';
		appIdBox.oninput = showSecretHint;
		form.querySelectorAll('[data-f-app]').forEach(function (chipBtn) {
			chipBtn.onclick = function () {
				appIdBox.value = chipBtn.getAttribute('data-f-app');
				showSecretHint();
			};
		});
		showSecretHint();
		var handlers = {
			cancel: function () {
				modal.close();
			},
			login: function () {
				login(form);
			},
			manual: function () {
				var folded = form.querySelector('.msc-manual');
				folded.hidden = !folded.hidden;
			},
			go: function () {
				return connectByHand(form);
			},
		};
		Object.keys(handlers).forEach(function (field) {
			form.querySelector('[data-f="' + field + '"]').onclick = handlers[field];
		});
		setTimeout(function () {
			try {
				form.querySelector('[data-f="app_id"]').focus();
			} catch (e) {}
		}, 30);
	}

	function displayName(a) {
		return a.page_name || (a.username ? '@' + a.username : '') || a.label || a.page_id || '';
	}

	// Disconnect through the shared channel-account delete (also takes it off any bot).
	async function disconnectPage(card, id) {
		var account =
			fbAccounts()
				.concat(threadsAccounts())
				.filter(function (x) {
					return x.id === id;
				})[0] || {};
		var botNames = (account.bots || [])
			.map(function (bot) {
				return bot.name;
			})
			.filter(Boolean);
		var question = say(botNames.length ? 'msc.remove_q_bot' : 'msc.remove_q', {
			page: displayName(account),
			bot: botNames.join(', '),
		});
		if (!window.confirm(question)) return;
		var out = card.querySelector('.msc-slot');
		out.innerHTML = metaLine(say('msc.working'));
		var r;
		try {
			var form = new FormData();
			form.append('go_khoi_bot', '1');
			var res = await fetch('/channels/accounts/' + encodeURIComponent(id) + '/delete', {
				method: 'POST',
				body: form,
			});
			r = await res.json();
		} catch (e) {
			r = { ok: false, error: say('msc.err_net') };
		}
		if (!r || !r.ok) {
			out.innerHTML = note((r && r.error) || say('msc.err_net'));
			return;
		}
		if (r.bot_tat) window.alert(say('msc.removed_bot_off', { bot: r.bot_tat }));
		await refreshCard();
		var modal = connModal();
		if (modal) modal.close();
		if (fbAccounts().length || threadsAccounts().length) openPages();
	}

	async function runCardAction(card, id, what) {
		if (what === 'remove') {
			disconnectPage(card, id);
			return;
		}
		if (what === 'th_renew') {
			openThreadsForm();
			return;
		}
		var out;
		if (what === 'th_check') {
			out = card.querySelector('.msc-slot');
			out.innerHTML = metaLine(say('msc.working'));
			var threadCheck = await request('/threads/check', { account_id: id });
			out.innerHTML = threadCheck.ok
				? checkReport(threadCheck.check)
				: note(threadCheck.error || say('msc.err_net'));
			return;
		}
		if (what === 'renew') {
			var account =
				fbAccounts().filter(function (x) {
					return x.id === id;
				})[0] || {};
			openForm(account);
			return;
		}
		out = card.querySelector('.msc-slot');
		out.innerHTML = metaLine(say('msc.working'));
		var r = await request('/messenger/check', { account_id: id, repair: what === 'repair' });
		if (!r.ok) {
			out.innerHTML = note(r.error || say('msc.err_net'));
			return;
		}
		out.innerHTML = checkReport(r.check) + repairErrorsHtml(r);
	}

	// `el` is the slot under the connected list.
	function mount(el) {
		mountEl = el || null;
		if (mountEl) refreshCard();
	}

	var exported = {
		mount: mount,
		openForm: openForm,
		catCard: catCard,
		groupHtml: groupHtml,
		checklistHtml: checklistHtml,
		summaryHtml: summaryHtml,
		accountHtml: accountHtml,
		formHtml: formHtml,
		addToConnCount: addToConnCount,
		openPages: openPages,
		pickHtml: pickHtml,
		appsHtml: appsHtml,
		thFormHtml: thFormHtml,
		thAccHtml: thAccHtml,
		openThreadsForm: openThreadsForm,
		resultsHtml: resultsHtml,
		commentSelect: commentSelect,
		guideUrl: guideUrl,
		igRowHtml: igRowHtml,
		fold: fold,
		searchText: searchText,
		wireSearch: wireSearch,
	};
	if (hasWindow()) window.NaotaMessenger = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
