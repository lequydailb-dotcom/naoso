// inbox-channels.js: the Channels tab of the Chatbot page (Chatbot v5).
//
// Left side: every nick and Page of the open brain, grouped by channel under its real logo, with
// "Connect a new channel" and, per channel, "Put an A.I. on several ..." (tick, pick a bot, Save).
// Right side: the picked nick or Page with ONE dropdown "A.I. on duty here" (Cancel and Save show
// up only after a change, and "No A.I. needed" is a choice of its own), an Info button that opens
// the account card in a popup (record switch, history import, edit, delete, bot settings), and the
// chats of that account. Each chat has an "A.I. here" switch (POST /conversations/{id}/ai), says
// who is handling it, offers Allow when someone called the A.I., and opens the chat.
//
// conversations.js owns the page and passes in a context object (helpers, the account list,
// actions), so the channel logic exists once. Screen words say "A.I." and "bạn" in Vietnamese; the
// keys are `ib.kn_*`.
(function () {
	'use strict';

	// The chats of the picked nick or Page come one page at a time (a nick with 289 chats used to draw
	// them all), and the search goes to the server so it finds a chat on any page.
	var PAGE = 20;
	// Dropdown value for "No A.I. needed": no bot, and the account no longer counts as a job.
	var NO_AI = '__none';

	var ctx = null; // the context conversations.js hands over
	var root = null;
	var searchTimer = null;
	var view = {
		picked: '', // account key shown on the right
		detail: false, // phones: the right side is showing
		pending: null, // {key, val}: the dropdown changed and is not saved yet
		chats: [],
		chatsOf: '',
		chatQuery: '',
		page: 0,
		total: 0,
		treeQuery: '', // the search over the channel list on the left
		saving: false,
		bots: null, // [{id, name, enabled}] of the open brain
	};

	function tr(key, values) {
		return window.t(key, values);
	}

	function esc(text) {
		return ctx.esc(text);
	}

	function icon(name) {
		return ctx.ic(name);
	}

	function render(body, context) {
		ctx = context;
		root = body;
		body.innerHTML =
			'<div class="ib-v5 kn-wrap"><div class="kn-grid"><div class="kn-tree"></div><div class="kn-pane"></div></div></div>';
		body.addEventListener('click', handleClick);
		body.addEventListener('change', handleChange);
		body.addEventListener('input', handleInput);
		paint();
		fetchBots();
		ctx.reloadAccounts().then(paint, paint);
	}

	async function fetchBots() {
		try {
			var reply = await ctx.api('/chatbots?brain=' + encodeURIComponent(ctx.brain()));
			view.bots = (reply.bots || []).map((bot) => ({
				id: bot.id,
				name: bot.name,
				enabled: !!bot.enabled,
			}));
		} catch (err) {
			view.bots = [];
		}
		drawPane();
	}

	// Accounts --------------------------------------------------------------------------------------

	function accounts() {
		return ctx.accounts().filter((entry) => entry && entry.account_key);
	}

	function accountOf(key) {
		return accounts().find((entry) => entry.account_key === key) || null;
	}

	function unitWord(channel) {
		var personal = ctx.channel(channel).kind === 'account';
		return tr(personal ? 'ib.kn_unit_nick' : 'ib.kn_unit_page');
	}

	function dutyValue(account) {
		return account.bot_id || (account.no_bot ? NO_AI : '');
	}

	// Something to do here: an error, or no bot while the owner never said none is needed.
	function needsWork(account) {
		return !!account.loi || (!account.bot_id && !account.no_bot);
	}

	function paint() {
		if (!root || !document.body.contains(root)) return;
		var list = accounts();
		if (!view.picked || !accountOf(view.picked)) {
			view.picked = list.length ? list[0].account_key : '';
		}
		var grid = root.querySelector('.kn-grid');
		if (grid) grid.classList.toggle('det', view.detail);
		drawChannelList();
		drawPane();
	}

	// Left side: the channel list -------------------------------------------------------------------

	function drawChannelList() {
		var tree = root.querySelector('.kn-tree');
		if (!tree) return;
		var list = accounts();
		var everyBrain = ctx.allBrains();
		// Name the brain that filters the list: a shorter list needs its reason on screen.
		var scope = everyBrain
			? tr('ht.tk_loc_tat_ca')
			: tr('ht.tk_loc_brain', { brain: ctx.brainName() });
		var searchLabel = esc(tr('ib.kn_tree_q'));
		var toolbar =
			`<div class="kn-top"><button type="button" class="s-btn kn-add">${icon('plus')} ${esc(tr('ib.kn_add'))}</button>` +
			`<label class="kn-allbr"><input type="checkbox" class="kn-allbr-cb"${everyBrain ? ' checked' : ''}> ` +
			`<span>${esc(tr('ht.tk_xem_moi_brain'))}</span></label>` +
			`<span class="kn-brain">${icon('brain')} ${esc(scope)}</span></div>`;
		var search = list.length
			? `<input type="search" class="kn-tq" placeholder="${searchLabel}" aria-label="${searchLabel}">`
			: '';
		tree.innerHTML = toolbar + search + `<div class="kn-secs">${channelSectionsHtml(list)}</div>`;
		var searchBox = tree.querySelector('.kn-tq');
		if (searchBox) searchBox.value = view.treeQuery;
	}

	// Lower case without Vietnamese marks, so "zalo vu" finds "Zalo An".
	function fold(value) {
		var plain = String(value || '')
			.toLowerCase()
			.normalize('NFD');
		return plain.replace(/[\u0300-\u036f]/g, '').replace(/\u0111/g, 'd');
	}

	function rowDot(account) {
		if (account.loi) return 'w-you';
		if (account.bot_id) return account.bot_enabled ? 'w-ai' : 'w-log';
		return account.no_bot ? 'w-log' : 'w-you';
	}

	function rowSubtitle(account) {
		if (!account.bot_id) return tr(account.no_bot ? 'ib.kn_no_ai' : 'ib.pk_no_ai');
		var paused = account.bot_enabled ? '' : ' · ' + tr('ib.kn_bot_off_s');
		return tr('ib.pk_ai', { bot: account.bot_name }) + paused;
	}

	function accountRow(account, waitingByAccount) {
		var waiting = Number(waitingByAccount[account.account_key]) || 0;
		var notes =
			(waiting ? ` · <span class="kn-you">${esc(tr('ib.kn_you_n', { n: waiting }))}</span>` : '') +
			(account.loi ? ` · <span class="kn-err">${esc(tr('ht.tk_loi'))}</span>` : '');
		var picked = account.account_key === view.picked ? ' on' : '';
		return (
			`<button type="button" class="kn-row${picked}" data-k="${esc(account.account_key)}">` +
			`<span class="kn-rt"><b>${esc(account.label)}</b><small>${esc(rowSubtitle(account))}${notes}</small></span>` +
			`<span class="ib-dot ${rowDot(account)}"></span></button>`
		);
	}

	function channelSection(channel, members, searching, waitingByAccount) {
		var unit = unitWord(channel);
		var head =
			`<div class="kn-sh">${ctx.logo(channel, '22px')}<b>${esc(ctx.channelName(channel))}</b>` +
			`<small>${esc(tr('ib.kn_count', { n: members.length, unit: unit }))}</small></div>`;
		var bulk =
			members.length > 1 && !searching
				? `<button type="button" class="ib-link kn-bulk" data-ch="${esc(channel)}">${icon('sparkles')} ${esc(tr('ib.kn_bulk', { unit: unit }))}</button>`
				: '';
		var rows = members.map((account) => accountRow(account, waitingByAccount)).join('');
		return `<section class="kn-sec">${head}${bulk}${rows}</section>`;
	}

	// The channel sections, narrowed by the search: a nick or Page matches on its name, its channel
	// or the bot on duty.
	function channelSectionsHtml(list) {
		if (!list.length) {
			return `<div class="ht-empty">${icon('plug')}<b>${esc(tr('ht.tk_rong'))}</b></div>`;
		}
		var query = fold(view.treeQuery).trim();
		var matches = (account) =>
			[account.label, ctx.channelName(account.channel), account.bot_name].some((field) =>
				fold(field).includes(query),
			);
		var shown = query ? list.filter(matches) : list;
		if (!shown.length) return `<div class="ht-empty small">${esc(tr('ib.kn_tree_none'))}</div>`;
		var waitingByAccount = ctx.youByAcc();
		var channels = [...new Set(shown.map((account) => account.channel))];
		return channels
			.map((channel) =>
				channelSection(
					channel,
					shown.filter((account) => account.channel === channel),
					!!query,
					waitingByAccount,
				),
			)
			.join('');
	}

	// Right side: the picked nick or Page -----------------------------------------------------------

	function option(value, label, selected) {
		return `<option value="${esc(value)}"${selected ? ' selected' : ''}>${esc(label)}</option>`;
	}

	function botOptions(chosen) {
		var bots = view.bots || [];
		var options = [
			option('', tr('ib.kn_none_yet'), chosen === ''),
			option(NO_AI, tr('ib.kn_no_ai'), chosen === NO_AI),
			...bots.map((bot) => option(bot.id, bot.name, bot.id === chosen)),
		];
		// The bot on duty may belong to another brain (accounts are global): keep it in the list so
		// Save never moves it without a word.
		var account = accountOf(view.picked);
		var listed = bots.some((bot) => bot.id === chosen);
		if (chosen && chosen !== NO_AI && !listed && account) {
			options.push(option(chosen, account.bot_name || chosen, true));
		}
		return options.join('');
	}

	function drawPane() {
		var pane = root && root.querySelector('.kn-pane');
		if (!pane) return;
		var account = accountOf(view.picked);
		if (!account) {
			pane.innerHTML = `<div class="ht-empty">${icon('plug')}<b>${esc(tr('ib.kn_pick'))}</b></div>`;
			return;
		}
		var saved = dutyValue(account);
		var editing = view.pending && view.pending.key === account.account_key;
		var shownValue = editing ? view.pending.val : saved;
		var changed = shownValue !== saved;
		var chatSearch = esc(tr('ib.kn_q'));
		pane.innerHTML =
			`<div class="kn-ph"><button type="button" class="s-btn-ghost kn-back" aria-label="${esc(tr('ib.back'))}">${icon('arrow-left')}</button>` +
			`<h3>${ctx.logo(account.channel, '24px')} <span>${esc(account.label)}</span></h3>` +
			`<div class="kn-assign"><label for="knBot">${esc(tr('ib.kn_duty', { unit: unitWord(account.channel) }))}</label>` +
			`<select id="knBot" class="kn-bot">${botOptions(shownValue)}</select>` +
			(changed ? saveControls() : '') +
			infoButton(account) +
			`</div></div>` +
			`<div class="kn-ch"><div class="kn-chh"><b>${esc(tr('ib.kn_chats'))}</b>` +
			`<input type="search" class="kn-q" placeholder="${chatSearch}" aria-label="${chatSearch}"></div>` +
			`<div class="kn-list">${chatRows(account)}</div></div>`;
		pane.querySelector('.kn-q').value = view.chatQuery;
		if (view.chatsOf !== account.account_key) fetchChats(account.account_key, view.page);
	}

	function saveControls() {
		return (
			`<span class="kn-unsaved">${esc(tr('ib.kn_unsaved'))}</span>` +
			`<button type="button" class="s-btn-ghost kn-cancel">${esc(tr('common.cancel'))}</button>` +
			`<button type="button" class="s-btn kn-save"${view.saving ? ' disabled' : ''}>${icon('check')} ${esc(tr('common.save'))}</button>`
		);
	}

	// The account card sits behind this button (it used to take the top of the pane). A red dot marks
	// an account with an error, so hiding the card never hides the error.
	function infoButton(account) {
		var hint = account.loi ? ` title="${esc(account.loi)}"` : '';
		var badDot = account.loi ? '<span class="kn-info-bad" aria-hidden="true"></span>' : '';
		return (
			`<button type="button" class="s-btn-ghost kn-info" aria-haspopup="dialog"${hint}>` +
			`${icon('info')} ${esc(tr('ib.kn_info'))}${badDot}</button>`
		);
	}

	function chatRow(chat, account, inbox) {
		var name = chat.title || chat.customer_name || chat.external_chat_id;
		var who = inbox && inbox.WHO.indexOf(chat.who) >= 0 ? chat.who : 'log';
		var on = !!chat.ai_allowed;
		var allow =
			chat.ai_pending && !on && account.bot_id
				? `<button type="button" class="s-btn kn-allow" data-id="${chat.id}">${esc(tr('ib.allow'))}</button>`
				: '';
		var kind = tr(chat.chat_type === 'group' ? 'ht.nhom' : 'ib.kn_private');
		var switchLabel = esc(tr('ib.kn_ai_here') + ': ' + name);
		return (
			`<div class="kn-chat w-${who}">${ctx.avatar(chat, name)}` +
			`<span class="kn-ct"><b>${esc(name)}</b><small><span class="ib-dot w-${who}"></span> ` +
			`${esc(inbox ? inbox.whoSentence(chat) : '')} · ${esc(kind)}</small>` +
			`<span class="kn-ca">${allow}<button type="button" class="ib-link kn-open" data-id="${chat.id}">${esc(tr('ib.kn_open'))}</button></span></span>` +
			`<label class="kn-sw"><span>${esc(tr('ib.kn_ai_here'))}</span>` +
			`<button type="button" class="ib-tg${on ? ' on' : ''}" role="switch" aria-checked="${on}" data-id="${chat.id}"` +
			`${account.bot_id ? '' : ' aria-disabled="true"'} aria-label="${switchLabel}"></button></label></div>`
		);
	}

	function chatRows(account) {
		if (view.chatsOf !== account.account_key) {
			return `<div class="ht-empty small pg-loading">${esc(tr('common.loading'))}</div>`;
		}
		if (!view.chats.length) {
			var empty = view.chatQuery ? 'ht.khong_khop' : 'ib.kn_no_chats';
			return `<div class="ht-empty small">${esc(tr(empty))}</div>`;
		}
		var inbox = window.NaotaInboxV5;
		return view.chats.map((chat) => chatRow(chat, account, inbox)).join('') + pagerMarkup();
	}

	// "21-40 of 289" between Previous and Next; nothing when every chat fits on one page.
	function pagerMarkup() {
		var pages = Math.max(1, Math.ceil(view.total / PAGE));
		if (pages <= 1) return '';
		var first = view.page * PAGE + 1;
		var last = Math.min(view.total, first + view.chats.length - 1);
		var step = (target, usable, inside) =>
			`<button type="button" class="s-btn-ghost kn-pg" data-pg="${target}"${usable ? '' : ' disabled'}>${inside}</button>`;
		var range = tr('ib.kn_range', { from: first, to: last, n: view.total });
		return (
			`<nav class="kn-pager" aria-label="${esc(tr('ib.kn_pages'))}">` +
			step(
				view.page - 1,
				view.page > 0,
				`${icon('chevron-left')}<span>${esc(tr('ib.kn_prev'))}</span>`,
			) +
			`<span class="kn-pg-n" aria-live="polite">${esc(range)}</span>` +
			step(
				view.page + 1,
				view.page + 1 < pages,
				`<span>${esc(tr('ib.kn_next'))}</span>${icon('chevron-right')}`,
			) +
			'</nav>'
		);
	}

	function redrawChatList(key) {
		var list = root && root.querySelector('.kn-list');
		var account = accountOf(key);
		if (list && account) list.innerHTML = chatRows(account);
	}

	// One page of the account's chats. Page 0 also brings the count of every match, which the later
	// pages keep using.
	async function fetchChats(key, page) {
		var wanted = Math.max(0, page || 0);
		var query = view.chatQuery;
		var url =
			'/conversations?limit=' +
			PAGE +
			'&offset=' +
			wanted * PAGE +
			'&account_ids=' +
			encodeURIComponent(key) +
			(query ? '&q=' + encodeURIComponent(query) : '');
		view.chatsOf = '';
		try {
			var reply = await ctx.api(url);
			if (key !== view.picked || query !== view.chatQuery) return;
			view.chats = reply.items || [];
			view.page = wanted;
			if (reply.total != null) view.total = reply.total;
			else if (!wanted) view.total = view.chats.length;
			view.chatsOf = key;
		} catch (err) {
			view.chats = [];
			view.chatsOf = key;
		}
		redrawChatList(key);
	}

	// Events ----------------------------------------------------------------------------------------

	function pickAccount(button) {
		view.picked = button.dataset.k;
		view.pending = null;
		view.chatQuery = '';
		view.page = 0;
		view.detail = true;
		paint();
	}

	function turnPage(button) {
		fetchChats(view.picked, parseInt(button.dataset.pg, 10)).then(() => {
			var top = root.querySelector('.kn-ch');
			if (top && top.scrollIntoView) top.scrollIntoView({ block: 'start' });
		});
	}

	function focusDropdown() {
		var dropdown = root.querySelector('.kn-bot');
		if (dropdown) dropdown.focus();
	}

	// With no bot on duty yet the dimmed switch says so when pressed, instead of a hint line above
	// the list.
	function flipSwitch(button) {
		var account = accountOf(view.picked);
		if (account && !account.bot_id) {
			ctx.toast(tr('ib.kn_need_bot', { unit: unitWord(account.channel) }));
			focusDropdown();
			return;
		}
		var id = parseInt(button.dataset.id, 10);
		var chat = view.chats.find((entry) => entry.id === id);
		if (chat) toggleAi(chat.id, !chat.ai_allowed);
	}

	// Button class -> what it does, checked in this order.
	var BUTTONS = [
		['kn-row', pickAccount],
		['kn-pg', turnPage],
		[
			'kn-back',
			() => {
				view.detail = false;
				paint();
			},
		],
		['kn-add', () => ctx.addAccount()],
		['kn-bulk', (button) => openBulk(button.dataset.ch)],
		[
			'kn-cancel',
			() => {
				view.pending = null;
				drawPane();
			},
		],
		['kn-save', () => saveOnDuty()],
		[
			'kn-info',
			(button) => {
				var account = accountOf(view.picked);
				if (account) openInfo(account, button);
			},
		],
		['kn-open', (button) => ctx.openChat(parseInt(button.dataset.id, 10))],
		['kn-allow', (button) => toggleAi(parseInt(button.dataset.id, 10), true)],
		['ib-tg', flipSwitch],
	];

	function handleClick(e) {
		var button = e.target.closest && e.target.closest('button');
		if (!button || !root.contains(button)) return;
		var match = BUTTONS.find((entry) => button.classList.contains(entry[0]));
		if (match) match[1](button);
	}

	function handleChange(e) {
		var field = e.target;
		if (field.classList.contains('kn-bot')) {
			view.pending = { key: view.picked, val: field.value };
			drawPane();
			focusDropdown();
		} else if (field.classList.contains('kn-allbr-cb')) {
			ctx.setAllBrains(field.checked).then(paint, paint);
		}
	}

	function handleInput(e) {
		var field = e.target;
		if (field.classList.contains('kn-tq')) {
			view.treeQuery = field.value;
			var sections = root.querySelector('.kn-secs');
			if (sections) sections.innerHTML = channelSectionsHtml(accounts());
		} else if (field.classList.contains('kn-q')) {
			// The server searches every chat of the account; a short pause keeps each key press from
			// asking again.
			view.chatQuery = field.value.trim();
			clearTimeout(searchTimer);
			searchTimer = setTimeout(() => fetchChats(view.picked, 0), 300);
		}
	}

	// Saving the bot on duty ----------------------------------------------------------------------------

	// Saves the dropdown: a bot, no bot yet, or "No A.I. needed".
	async function saveOnDuty() {
		var account = accountOf(view.picked);
		if (!account || !view.pending || view.saving) return;
		var chosen = view.pending.val;
		var before = dutyValue(account);
		view.saving = true;
		drawPane();
		var result = await assignBot(account, chosen);
		view.saving = false;
		if (!result.ok) {
			ctx.toast(tr('ht.act_fail', { err: result.error }));
			drawPane();
			return;
		}
		view.pending = null;
		var message = result.bot_tat
			? tr('ib.kn_saved_off', { bot: result.bot_tat })
			: tr('ib.kn_saved');
		ctx.toast(message, () => assignBot(account, before).then(reloadAfterSave));
		reloadAfterSave();
	}

	async function assignBot(account, val) {
		var declined = val === NO_AI;
		var botUrl = '/channels/accounts/' + encodeURIComponent(account.id) + '/bot';
		try {
			var reply = await ctx.api(botUrl, {
				method: 'POST',
				body: ctx.fd({ bot_id: declined ? '' : val }),
			});
			if (declined || !val) {
				var mark = { account_key: account.account_key, on: declined ? '1' : '0' };
				await ctx.api('/channels/no-bot', { method: 'POST', body: ctx.fd(mark) });
			}
			return { ok: true, bot_tat: reply.bot_tat || '' };
		} catch (err) {
			return { ok: false, error: err.message };
		}
	}

	function reloadAfterSave() {
		view.chatsOf = '';
		ctx.reloadAccounts().then(paint, paint);
	}

	function postAi(id, on) {
		return ctx.api('/conversations/' + id + '/ai', {
			method: 'POST',
			body: ctx.fd({ on: on ? '1' : '0' }),
		});
	}

	async function toggleAi(id, on) {
		try {
			await postAi(id, on);
		} catch (err) {
			ctx.toast(tr('ht.act_fail', { err: err.message }));
			return;
		}
		var undo = () => postAi(id, !on).then(() => fetchChats(view.picked, view.page));
		ctx.toast(tr(on ? 'ib.kn_on' : 'ib.kn_off'), undo);
		fetchChats(view.picked, view.page);
	}

	// Popups ----------------------------------------------------------------------------------------

	// Puts a popup over the page. It goes on a press outside its form, on Escape, or when the returned
	// dismiss runs; onGone runs right after it went.
	function showModal(markup, onGone) {
		var overlay = document.createElement('div');
		overlay.className = 'ht-modal';
		overlay.innerHTML = markup;
		document.body.appendChild(overlay);
		var dismiss = () => {
			if (!overlay.parentNode) return;
			overlay.parentNode.removeChild(overlay);
			if (onGone) onGone();
		};
		overlay.onmousedown = (e) => {
			if (e.target === overlay) dismiss();
		};
		overlay.addEventListener('keydown', (e) => {
			if (e.key === 'Escape') dismiss();
		});
		return { overlay: overlay, dismiss: dismiss };
	}

	// The account card of the picked nick or Page in a popup: the card the pane used to show above the
	// chats, plus "Bot settings". A card button that leads elsewhere (view chats, Connections, edit)
	// closes the popup first.
	function openInfo(account, returnFocus) {
		var heading = esc(tr('ib.kn_info_title', { unit: unitWord(account.channel) }));
		var settings = account.bot_id
			? `<div class="ht-form-acts"><button type="button" class="s-btn-ghost kn-botset">${icon('settings')} ${esc(tr('ib.kn_bot_settings'))}</button></div>`
			: '';
		var popup = showModal(
			`<div class="ht-form ib-v5 kn-infobox" role="dialog" aria-modal="true" aria-label="${heading}">` +
				`<div class="kn-ih"><h3>${heading}</h3>` +
				`<button type="button" class="s-btn-ghost kn-ix" aria-label="${esc(tr('common.close'))}">${icon('x')}</button></div>` +
				`<div class="kn-card"></div>${settings}</div>`,
			() => {
				if (returnFocus && document.body.contains(returnFocus)) returnFocus.focus();
			},
		);
		var cardSlot = popup.overlay.querySelector('.kn-card');
		var card = ctx.accountCard(account);
		if (card) cardSlot.appendChild(card);
		var closeButton = popup.overlay.querySelector('.kn-ix');
		closeButton.onclick = popup.dismiss;
		var botSettings = popup.overlay.querySelector('.kn-botset');
		if (botSettings) {
			botSettings.onclick = () => {
				popup.dismiss();
				ctx.openBot(account.bot_id);
			};
		}
		// A card button runs its own handler first (the click reaches the slot after the button), and
		// then the popup goes.
		cardSlot.addEventListener('click', (e) => {
			var cardAction = e.target.closest && e.target.closest('.ht-acc-acts button');
			if (cardAction) setTimeout(popup.dismiss, 0);
		});
		closeButton.focus();
	}

	function bulkRow(account) {
		var state = account.bot_id ? tr('ib.pk_ai', { bot: account.bot_name }) : tr('ib.pk_no_ai');
		return (
			`<label class="kn-bl"><input type="checkbox" value="${esc(account.id)}"${account.bot_id ? '' : ' checked'}> ` +
			`${ctx.logo(account.channel)} <span>${esc(account.label)}</span><small>${esc(state)}</small></label>`
		);
	}

	// Saves "Put an A.I. on several": one request per ticked account, in order, then one line says how
	// many worked.
	async function saveBulk(popup, members, button) {
		var form = popup.overlay;
		var botId = form.querySelector('#knBulkBot').value;
		var ticked = form.querySelectorAll('input[type=checkbox]:checked');
		var ids = Array.from(ticked, (input) => input.value);
		if (!botId || !ids.length) return popup.dismiss();
		button.disabled = true;
		var problems = [];
		for (var id of ids) {
			var account = members.find((entry) => entry.id === id);
			var result = await assignBot(account, botId);
			if (!result.ok) problems.push(account.label + ': ' + result.error);
		}
		popup.dismiss();
		var worked = ids.length - problems.length;
		ctx.toast(
			problems.length
				? tr('ib.kn_bulk_some', { n: worked, err: problems[0] })
				: tr('ib.kn_bulk_done', { n: ids.length }),
		);
		reloadAfterSave();
	}

	// "Put an A.I. on several Pages": tick the accounts, pick a bot, Save.
	function openBulk(channel) {
		var members = accounts().filter((account) => account.channel === channel);
		var bots = view.bots || [];
		var heading = esc(tr('ib.kn_bulk', { unit: unitWord(channel) }));
		var choices = bots.map((bot) => `<option value="${esc(bot.id)}">${esc(bot.name)}</option>`);
		var popup = showModal(
			`<div class="ht-form ib-v5 kn-bulkbox" role="dialog" aria-label="${heading}">` +
				`<h3>${heading}</h3><p class="ib-hint">${esc(tr('ib.kn_bulk_hint'))}</p>` +
				members.map((account) => bulkRow(account)).join('') +
				`<label class="kn-bl-l" for="knBulkBot">${esc(tr('ib.kn_bulk_bot'))}</label>` +
				`<select id="knBulkBot">${choices.join('')}</select>` +
				(bots.length ? '' : `<p class="ib-hint">${esc(tr('ib.kn_bulk_nobot'))}</p>`) +
				`<div class="ht-form-acts"><button type="button" class="s-btn-ghost kn-bl-x">${esc(tr('common.cancel'))}</button>` +
				`<button type="button" class="s-btn kn-bl-ok"${bots.length ? '' : ' disabled'}>${icon('check')} ${esc(tr('common.save'))}</button></div></div>`,
		);
		popup.overlay.querySelector('.kn-bl-x').onclick = popup.dismiss;
		var save = popup.overlay.querySelector('.kn-bl-ok');
		save.onclick = () => saveBulk(popup, members, save);
		var firstField = popup.overlay.querySelector('input, select');
		if (firstField) firstField.focus();
	}

	// The number on the Channels tab: nicks and Pages that need something (an error, or no bot while
	// none was declined).
	function jobs(list) {
		return (list || []).filter((account) => needsWork(account)).length;
	}

	window.NaotaInboxChannels = { render: render, jobs: jobs, paint: paint, openInfo: openInfo };
})();
