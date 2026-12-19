// conversations-filters.js: filter state and row-menu data for the Conversations tab of the
// Chatbot page, used by conversations.js.
//
// Inbox filters exist because several bots in different fields share one inbox. Since Chatbot v5
// (chatbot-v5-spec) the controls are the channel picker, the quick "who is handling it" filters
// and the two-level Filter menu (their HTML lives in inbox-v5.js). This file holds what they
// share: the state, what the browser keeps of it, the query for GET /conversations, the tag chips
// and the "..." menu of a row.
//
// Everything here is a pure function that node can test without a DOM; drawing and events stay in
// conversations.js. Never use the long dash character in this file.
(() => {
	'use strict';

	const STORE_KEY = 'naota.inbox.filters';
	// "waiting" means "needs a reply", oldest wait first: one more choice in the status menu.
	// "hidden" (row menu "Hide conversation") shows only the chats the owner hid; every other choice
	// leaves those out. "The customer left a phone number or email" is a separate switch
	// (`contact`), so it combines with a status such as "needs a reply".
	const STATUSES = ['', 'unread', 'need_reply', 'waiting', 'human', 'hidden'];
	// Chatbot v5: the quick filters above the list say WHO is handling a chat (server field
	// `inbox_state`), and the channel picker ticks several accounts. "need_reply" and "human" moved
	// there ("Needs you", "You are handling"); `sanitize` moves a browser that saved them.
	const WHOS = ['', 'you', 'ai', 'owner'];
	const TYPES = ['', 'group', 'private'];
	// Also filterable: when the last message came (a quick range, or days picked on the calendar in
	// date-range.js), who wrote it, and pinned chats only.
	const LAST_BY = ['', 'customer', 'ai', 'human'];
	const RANGES = ['today', 'yesterday', 'd7', 'd30', 'd90', 'last_month', 'week', 'month'];
	const DAY = /^\d{4}-\d{2}-\d{2}$/;
	const TAG_ID = /^\d{1,9}$/;
	const ACCOUNT_ID = /^[A-Za-z0-9_.:@+-]{1,120}$/;
	const MENU_FILTERS = ['bot', 'status', 'type', 'channel', 'contact', 'when', 'lastBy', 'pinned'];

	const oneOf = (list, value) => (list.indexOf(value) >= 0 ? value : '');
	const flag = (value) => (value === '1' || value === true ? '1' : '');
	const clip = (value, size) => (typeof value === 'string' ? value.slice(0, size) : '');

	// A date filter: a known quick range, or a from/to pair of days put in order; else none.
	const cleanWhen = (when) => {
		if (!when || typeof when !== 'object') return null;
		if (RANGES.indexOf(when.preset) >= 0) return { preset: when.preset };
		const { from, to } = when;
		if (!DAY.test(String(from || '')) || !DAY.test(String(to || ''))) return null;
		return from <= to ? { from, to } : { from: to, to: from };
	};

	const tt = (key, vars) => window.t(key, vars);
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);

	// `contact` "1" keeps only chats where the customer left a phone or email. `who` is the quick
	// filter ("" for everyone), `accs` the ticked channel account keys, `tagsAny` / `tagsNone` the
	// tag ids (strings of digits) a chat must have / must not have.
	const emptyState = () => ({
		bot: '',
		status: '',
		type: '',
		channel: '',
		contact: '',
		who: '',
		accs: [],
		tagsAny: [],
		tagsNone: [],
		when: null,
		lastBy: '',
		pinned: '',
	});

	// Distinct strings of `raw` that match `pattern`, at most `limit` of them.
	const idList = (raw, pattern, limit) =>
		(Array.isArray(raw) ? raw : [])
			.map(String)
			.filter((id, at, all) => pattern.test(id) && all.indexOf(id) === at)
			.slice(0, limit);

	// Status and quick filter of a saved state. A browser from before v5 that saved "need reply"
	// or "I handle it" as a status gets the matching quick filter instead.
	const statusAndWho = (saved) => {
		const status = oneOf(STATUSES, saved.status);
		const moved = { need_reply: 'you', human: 'owner' };
		const who = WHOS.indexOf(saved.who) >= 0 ? saved.who : moved[status] || '';
		return { status: moved[status] ? '' : status, who };
	};

	// Anything odd (left by an older build, or edited by hand in the browser) falls back to "no
	// filter", so the inbox is never left empty by a bad value.
	const sanitize = (raw) => {
		const saved = raw && typeof raw === 'object' ? raw : {};
		const { status, who } = statusAndWho(saved);
		const tagsAny = idList(saved.tagsAny, TAG_ID, 50);
		const single = String(saved.tag || '');
		if (TAG_ID.test(single) && tagsAny.indexOf(single) < 0) tagsAny.push(single);
		return {
			bot: clip(saved.bot, 80),
			status,
			type: oneOf(TYPES, saved.type),
			channel: clip(saved.channel, 40),
			// An early build saved "contact" as a status; that browser keeps the filter it chose.
			contact: flag(saved.contact) || (saved.status === 'contact' ? '1' : ''),
			who,
			accs: idList(saved.accs, ACCOUNT_ID, 200),
			tagsAny,
			tagsNone: idList(saved.tagsNone, TAG_ID, 50),
			when: cleanWhen(saved.when),
			lastBy: oneOf(LAST_BY, saved.lastBy),
			pinned: flag(saved.pinned),
		};
	};

	// The browser store may be empty, blocked or throwing (a private window); everything must still
	// work without it. With nothing saved about "who" yet (a first visit, or a browser from before
	// v5) the list opens on "Needs you".
	const load = () => {
		let saved = null;
		try {
			saved = JSON.parse(window.localStorage.getItem(STORE_KEY) || '{}');
		} catch (err) {
			saved = null;
		}
		const state = sanitize(saved);
		const choseWho = !!saved && typeof saved === 'object' && 'who' in saved;
		if (!choseWho && !state.who) state.who = 'you';
		return state;
	};

	const save = (state) => {
		try {
			window.localStorage.setItem(STORE_KEY, JSON.stringify(sanitize(state)));
		} catch (err) {
			// Nothing to do when the browser refuses to store it.
		}
	};

	// How many filters the Filter menu holds; the quick "who" filters and the channel picker have
	// controls of their own.
	const activeCount = (state) => {
		const clean = sanitize(state);
		const set = MENU_FILTERS.filter((name) => !!clean[name]).length;
		return set + clean.tagsAny.length + clean.tagsNone.length;
	};

	// The days of the date filter. A quick range becomes days on every request, so "last 7 days"
	// moves along with the calendar.
	const whenDays = (when) => {
		const ranges = window.NaotaDateRange;
		if (!when) return when;
		if (ranges) return ranges.dates(when);
		return when.from ? when : null;
	};

	// Query string for GET /conversations, filters in use only. Values went through `sanitize`,
	// so joining them in is safe.
	const query = (state) => {
		const clean = sanitize(state);
		const parts = [];
		const add = (on, text) => on && parts.push(text);
		add(clean.bot, '&bot_id=' + encodeURIComponent(clean.bot));
		if (clean.status === 'waiting') parts.push('&status=need_reply&sort=waiting');
		else add(clean.status, '&status=' + encodeURIComponent(clean.status));
		add(clean.type, '&chat_type=' + encodeURIComponent(clean.type));
		add(clean.channel, '&channel=' + encodeURIComponent(clean.channel));
		add(clean.contact, '&has_contact=1');
		add(clean.who, '&who=' + clean.who);
		add(clean.accs.length, '&account_ids=' + encodeURIComponent(clean.accs.join(',')));
		add(clean.tagsAny.length, '&tags_any=' + clean.tagsAny.join(','));
		add(clean.tagsNone.length, '&tags_none=' + clean.tagsNone.join(','));
		const days = whenDays(clean.when);
		add(days && days.from && days.to, days && '&from=' + days.from + '&to=' + days.to);
		add(clean.lastBy, '&last_by=' + clean.lastBy);
		add(clean.pinned, '&pinned=1');
		return parts.join('');
	};

	// The fixed tag palette (server conversations.TAG_COLORS); an unknown colour is drawn grey.
	const TAG_COLORS = ['gray', 'red', 'orange', 'yellow', 'green', 'teal', 'blue', 'purple', 'pink'];
	const tagColor = (color) => (TAG_COLORS.indexOf(color) >= 0 ? color : 'gray');
	const tagChip = (tag) =>
		`<span class="ht-tag" data-c="${tagColor(tag.color)}" title="${esc(tag.name)}">` +
		`${esc(tag.name)}</span>`;

	// Chips on a list row: the first `max` tags, then "+N" for the rest, named in its tooltip.
	const tagChips = (tags, max) => {
		const all = tags || [];
		const shown = max || 2;
		const chips = all.slice(0, shown).map(tagChip).join('');
		if (all.length <= shown) return chips;
		const rest = all
			.slice(shown)
			.map((tag) => tag.name)
			.join(', ');
		return chips + `<span class="ht-tag-more" title="${esc(rest)}">+${all.length - shown}</span>`;
	};

	// The "..." menu of a conversation row, much like Zalo's row menu.
	//
	// What the platform of a chat lets Naota do, as in Messenger's own menu. It is the same table as
	// `_CAN` in server/conversation_actions.py: Messenger blocks and shows a profile, Instagram shows
	// a profile, a comment thread is deleted on Facebook or Instagram, a Zalo personal chat does all
	// three.
	const MESSENGER_PREFIXES = [
		['cmt:', 'fb_comment'],
		['igc:', 'ig_comment'],
		['ig:', 'ig_dm'],
	];
	const chatKind = (chat) => {
		const info = chat || {};
		const ref = String(info.external_chat_id || '');
		switch (info.channel) {
			case 'messenger': {
				const hit = MESSENGER_PREFIXES.find(([prefix]) => ref.indexOf(prefix) === 0);
				return hit ? hit[1] : 'messenger_dm';
			}
			case 'zalo_personal':
				return info.chat_type === 'group' ? 'zalo_group' : 'zalo_private';
			case 'threads':
				return 'threads_comment';
			default:
				return '';
		}
	};
	// "block" means blocked ON THE PLATFORM; every other chat still gets Block, done inside Naota
	// only (the owner, 2026-11-20: "chặn thì ở các kênh luôn"). "leave" leaves a Zalo group (the
	// owner, same day: "nút rời nhóm ở zalo"). On Threads only the author can delete a reply, so
	// Delete hides it under the post.
	const CAN = {
		messenger_dm: ['profile', 'block'],
		ig_dm: ['profile'],
		fb_comment: ['delete_remote'],
		ig_comment: ['delete_remote'],
		zalo_private: ['profile', 'block', 'delete_remote'],
		zalo_group: ['delete_remote', 'leave'],
		threads_comment: ['profile', 'delete_remote'],
	};
	const platformActs = (chat) => CAN[chatKind(chat)] || [];

	// The i18n key of a rename line, picked by how far the new name reaches on the platform.
	const RENAME_KEYS = {
		sub: {
			title: 'ht.rm_rename_sub_title',
			alias: 'ht.rm_rename_sub_alias',
			'': 'ht.rm_rename_sub_local',
		},
		hint: {
			title: 'ht.rename_hint_title',
			alias: 'ht.rename_hint_alias',
			'': 'ht.rename_hint_local',
		},
	};
	const renameText = (chat, kind) => {
		const reach = (chat && chat.rename_remote) || '';
		const keys = RENAME_KEYS[kind];
		const place = (chat && (chat.channel_label || chat.channel)) || '';
		return tt(keys[reach] || keys[''], { kenh: place });
	};
	const renameSub = (chat) => renameText(chat, 'sub');
	// The one-line hint of the rename box: what the new name does on the platform.
	const renameHint = (chat) => renameText(chat, 'hint');

	const modeRows = (chat) => {
		// The same three modes as the chat's "Who replies" bar (Chatbot v5): A.I. replies, A.I.
		// drafts and I approve, I reply.
		const mode = chat.mode === 'human' || chat.mode === 'draft' ? chat.mode : 'ai';
		const row = (act, icon, key, value) => ({ act, icon, key, on: mode === value, radio: true });
		return [
			{ sep: true, key: 'ht.rm_mode' },
			row('mode_ai', 'sparkles', 'ht.rm_mode_ai', 'ai'),
			row('mode_draft', 'pen-line', 'ib.m_draft', 'draft'),
			row('mode_human', 'hand', 'ht.rm_mode_human', 'human'),
		];
	};

	const copyRows = (contact) => {
		const text = String(contact);
		const isMail = text.indexOf('@') > 0;
		return [
			{ sep: true },
			{
				act: 'copy',
				icon: isMail ? 'mail' : 'phone',
				key: isMail ? 'ht.rm_copy_email' : 'ht.rm_copy_phone',
				sub: text,
			},
		];
	};

	// Block works on every channel: on the platform where it can, otherwise inside Naota only; the
	// second line says which.
	const blockRow = (blocked, can, kind) => {
		if (blocked) return { act: 'unblock', icon: 'circle-check', key: 'ht.rm_unblock' };
		let where = 'ht.rm_block_sub_zalo';
		if (can.indexOf('block') < 0) where = 'ht.rm_block_sub_local';
		else if (kind === 'messenger_dm') where = 'ht.rm_block_sub_fb';
		return { act: 'block', icon: 'ban', key: 'ht.rm_block', sub: tt(where) };
	};

	// Delete is always offered: where the platform allows it the chat (or the comment) goes there
	// too, otherwise only from Naota.
	const deleteRow = (can, kind) => {
		let where = 'ht.rm_delete_sub_local';
		if (kind === 'fb_comment' || kind === 'ig_comment') where = 'ht.rm_delete_sub_cmt';
		else if (kind === 'threads_comment') where = 'ht.rm_delete_sub_th';
		else if (can.indexOf('delete_remote') >= 0) where = 'ht.rm_delete_sub_zalo';
		return { act: 'delete', icon: 'trash-2', key: 'ht.rm_delete', danger: true, sub: tt(where) };
	};

	// The rows the menu offers for one conversation, in order. Plain data so node can test it;
	// conversations.js draws the menu and runs the actions. A row is {act, icon, key (i18n), sub
	// (second line), on (true or false for a row with a tick), more (opens a second view)}; a row
	// {sep: true, key} is a divider with an optional small heading.
	const rowMenuItems = (chat) => {
		const info = chat || {};
		const tags = info.tags || [];
		const can = platformActs(info);
		const kind = chatKind(info);
		const meta = info.metadata || {};
		const rows = [
			info.unread_count > 0
				? { act: 'read', icon: 'mail-open', key: 'ht.rm_read' }
				: { act: 'unread', icon: 'mail', key: 'ht.rm_unread' },
			info.pinned
				? { act: 'unpin', icon: 'pin-off', key: 'ht.rm_unpin' }
				: { act: 'pin', icon: 'pin', key: 'ht.rm_pin' },
			{
				act: 'tags',
				icon: 'tag',
				key: 'ht.rm_tags',
				more: true,
				sub: tags.length ? tags.map((tag) => tag.name).join(', ') : '',
			},
			// Rename reaches the platform where it can (`rename_remote` from the server: the name of
			// a Zalo or Telegram group, a Zalo friend's nickname), otherwise Naota only. The second
			// line says which.
			{ act: 'rename', icon: 'pencil', key: 'ht.rm_rename', sub: renameSub(info) },
		];
		if (info.bot_id && info.ai_allowed !== false) rows.push(...modeRows(info));
		if (info.contact) rows.push(...copyRows(info.contact));
		rows.push(
			{ sep: true },
			info.hidden
				? { act: 'unhide', icon: 'eye', key: 'ht.rm_unhide' }
				: { act: 'hide', icon: 'eye-off', key: 'ht.rm_hide', sub: tt('ht.rm_hide_sub') },
		);
		if (can.indexOf('profile') >= 0)
			rows.push({ act: 'profile', icon: 'circle-user', key: 'ht.rm_profile' });
		rows.push(blockRow(meta.blocked, can, kind));
		if (can.indexOf('leave') >= 0 && !meta.left) {
			const sub = tt('ht.rm_leave_sub');
			rows.push({ act: 'leave', icon: 'log-out', key: 'ht.rm_leave', danger: true, sub });
		}
		rows.push(deleteRow(can, kind));
		return rows;
	};

	// The Info panel's own actions: the very rows of the "..." menu, so the two never disagree on
	// what a chat allows or on what each row says.
	const INFO_ACTS = ['block', 'unblock', 'leave', 'delete'];
	const infoActItems = (chat) =>
		rowMenuItems(chat).filter((row) => INFO_ACTS.indexOf(row.act) >= 0);

	const noIcon = () => '';
	const SEPARATOR = '<div class="ht-rm-sep" role="separator"></div>';

	const rowRole = (row, checkable) => {
		if (!checkable) return 'menuitem';
		return row.radio ? 'menuitemradio' : 'menuitemcheckbox';
	};

	const rowEnd = (row, checkable, draw) => {
		if (checkable) return `<span class="ht-rm-end">${row.on ? draw('check') : ''}</span>`;
		return row.more ? `<span class="ht-rm-end">${draw('chevron-right')}</span>` : '';
	};

	const rowHtml = (row, draw, done) => {
		if (row.sep) {
			const heading = row.key ? `<div class="ht-rm-h">${esc(tt(row.key))}</div>` : '';
			return SEPARATOR + heading;
		}
		const checkable = typeof row.on === 'boolean';
		const confirmed = !!done && done === row.act;
		const classes =
			'ht-rm-it' +
			(row.on ? ' on' : '') +
			(confirmed ? ' done' : '') +
			(row.danger ? ' danger' : '');
		const attrs =
			` role="${rowRole(row, checkable)}" data-act="${esc(row.act)}"` +
			(checkable ? ` aria-checked="${row.on}"` : '') +
			(row.more ? ' aria-haspopup="menu"' : '');
		const label = esc(tt(confirmed ? 'ht.rm_copied' : row.key));
		const second = row.sub && !confirmed ? `<small>${esc(row.sub)}</small>` : '';
		return (
			`<button type="button" class="${classes}"${attrs}>` +
			`<span class="ht-rm-ic">${draw(confirmed ? 'check' : row.icon)}</span>` +
			`<span class="ht-rm-t"><span>${label}</span>${second}</span>` +
			rowEnd(row, checkable, draw) +
			'</button>'
		);
	};

	// HTML of the menu rows. `icon(name)` draws a Lucide icon (window.ic); `done` is the act that
	// just finished, which shows its confirmation in place of its label (copy shows "Copied").
	const rowMenuHtml = (items, icon, done) => {
		const draw = icon || noIcon;
		return (items || []).map((row) => rowHtml(row, draw, done)).join('');
	};

	// The Tags view of the menu: a back row, one row with a tick box per tag (in the owner's
	// order), then "New tag".
	const tagMenuHtml = (tags, onTags, icon) => {
		const draw = icon || noIcon;
		const ticked = {};
		(onTags || []).forEach((tag) => {
			ticked[tag.id] = true;
		});
		const tagRow = (tag) => {
			const on = !!ticked[tag.id];
			return (
				`<button type="button" class="ht-rm-it ht-rm-tag${on ? ' on' : ''}" role="menuitemcheckbox"` +
				` aria-checked="${on}" data-act="tag" data-tag="${esc(tag.id)}">` +
				`<span class="ht-tag-check">${on ? draw('check') : ''}</span>${tagChip(tag)}</button>`
			);
		};
		const rows = (tags || []).map(tagRow).join('');
		const back =
			'<button type="button" class="ht-rm-it ht-rm-back" role="menuitem" data-act="back">' +
			`<span class="ht-rm-ic">${draw('chevron-left')}</span>` +
			`<span class="ht-rm-t"><span>${esc(tt('ht.rm_back'))}</span></span></button>`;
		const none = `<div class="ht-rm-none">${esc(tt('ht.rm_tags_none'))}</div>`;
		const create =
			'<button type="button" class="ht-rm-it" role="menuitem" data-act="tag_new">' +
			`<span class="ht-rm-ic">${draw('plus')}</span>` +
			`<span class="ht-rm-t"><span>${esc(tt('ht.rm_tag_new'))}</span></span></button>`;
		return back + SEPARATOR + (rows || none) + SEPARATOR + create;
	};

	window.NaotaConvFilters = {
		emptyState,
		sanitize,
		load,
		save,
		activeCount,
		query,
		tagChips,
		tagChip,
		tagColor,
		TAG_COLORS,
		rowMenuItems,
		infoActItems,
		renameHint,
		rowMenuHtml,
		chatKind,
		platformActs,
		tagMenuHtml,
		WHOS,
	};
})();
