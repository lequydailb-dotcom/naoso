/* HTML builders for the Chatbot v5 inbox, used by conversations.js.
 *
 * Every function returns a string, so node can test them without a DOM: the channel picker
 * (several accounts can be ticked), the two-level Filter menu, the "who replies" bar of a chat,
 * the draft box, the "who" views of the list and the sentence for each "who is handling it" code
 * the server sends (server/inbox_state.py). Rendering and event wiring live in conversations.js.
 *
 * On screen Vietnamese writes "A.I." with dots and says "bạn"; the keys are `ib.*` in
 * dashboard/i18n. */
(function () {
	'use strict';

	const say = (key, vars) => window.t(key, vars);
	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const noIcon = () => '';
	const num = (value) => Number(value) || 0;
	const sumOf = (values) => values.reduce((total, value) => total + num(value), 0);
	const unique = (items) => items.filter((item, index) => items.indexOf(item) === index);

	// The four "who is handling it" colours; unknown values fall back to the log.
	const WHO = ['you', 'ai', 'owner', 'log'];
	const whoLabel = (who) => say('ib.who_' + (WHO.includes(who) ? who : 'log'));

	// Codes that have their own sentence; anything else reads as "not allowed".
	const WHO_SENTENCES = [
		'draft_ready',
		'waiting',
		'waiting_you',
		'bot_off_waiting',
		'ai',
		'draft_mode',
		'you',
		'not_allowed',
		'no_bot',
		'no_bot_wanted',
		'bot_off',
	];

	// One sentence for the coloured bar under the chat's name. In groups `khi` is the bot's
	// "reply when" setting.
	function whoSentence(chat) {
		const info = chat || {};
		const code = String(info.who_code || '');
		if (code === 'pending') return say('ib.wc_pending', { n: Number(info.ai_pending) || 1 });
		const groupAi = code === 'ai' && info.chat_type === 'group' && info.reply_when;
		if (groupAi) return say('ib.wc_ai_group', { khi: say('ib.khi_' + info.reply_when) });
		return say('ib.wc_' + (WHO_SENTENCES.includes(code) ? code : 'not_allowed'));
	}

	// The "who" view of the list is one dropdown rather than four chips (they wrapped onto two
	// lines in the narrow list column). The button shows the current view and its count; the
	// menu explains each view. `counts` is the server's who_counts, null on the first paint.
	const WHO_VIEWS = ['you', 'ai', 'owner', ''];
	function whoCount(view, counts) {
		const table = counts || {};
		return view ? num(table[view]) : sumOf(WHO.map((key) => table[key]));
	}
	const whoMark = (view, icon) => (view ? `<span class="ib-dot w-${view}"></span>` : icon('inbox'));
	const viewKey = (view) => 'ib.wq_' + (view || 'all');

	function whoButtonHtml(current, counts, icon) {
		const draw = icon || noIcon;
		const view = WHO_VIEWS.includes(current || '') ? current || '' : '';
		const badge = counts
			? `<span class="ib-qn${view === 'you' ? ' you' : ''}">${whoCount(view, counts)}</span>`
			: '';
		return (
			whoMark(view, draw) +
			`<span class="ib-who-t">${esc(say(viewKey(view)))}</span>` +
			badge +
			draw('chevron-down')
		);
	}

	function whoMenuHtml(current, counts, icon) {
		const draw = icon || noIcon;
		const option = (view) => {
			const picked = (current || '') === view;
			const classes = 'ib-wm-o' + (picked ? ' on' : '') + (view ? '' : ' all');
			const badge = counts ? `<span class="ib-qn">${whoCount(view, counts)}</span>` : '';
			return (
				`<button type="button" class="${classes}" role="menuitemradio" aria-checked="${picked}" data-who="${view}">` +
				whoMark(view, draw) +
				`<span class="ib-wm-t"><b>${esc(say(viewKey(view)))}</b><small>${esc(say(viewKey(view) + '_d'))}</small></span>` +
				badge +
				`<span class="ib-wm-ck">${picked ? draw('check') : ''}</span></button>`
			);
		};
		return WHO_VIEWS.map(option).join('');
	}

	// ---- Channel picker -------------------------------------------------------------------
	// `accounts`: the brain's channel accounts (GET /channels/accounts: account_key, channel,
	// label, bot_name...). `sel`: ticked account keys, empty meaning every channel. `you`:
	// "needs you" count per account key. `logo(channel)`: the channel's real logo
	// (Icons.kenh). `labelOf(channel)`: the channel's display name.
	function pickerSummary(accounts, sel) {
		const all = accounts || [];
		const ticked = sel || [];
		const picked = all.filter((account) => ticked.includes(account.account_key));
		if (picked.length === 0) {
			return { title: say('ib.pk_all'), sub: say('ib.pk_merge', { n: all.length }), channels: [] };
		}
		const channels = unique(picked.map((account) => account.channel));
		if (picked.length === 1) {
			return { title: picked[0].label || '', sub: '', channels, one: picked[0] };
		}
		return {
			title: say('ib.pk_n', { n: picked.length }),
			sub: picked.map((account) => account.label).join(', '),
			channels,
		};
	}

	const lower = (value) => String(value || '').toLowerCase();

	function pickerAllRow(everything, total, draw) {
		const count = total ? `<span class="ib-cnt">${total}</span>` : '';
		return (
			`<label class="ib-pk-it${everything ? ' on' : ''}">` +
			`<input type="checkbox" class="ib-pk-all"${everything ? ' checked' : ''}>` +
			`<span class="ib-pk-logo">${draw('layers')}</span>` +
			`<span class="ib-pk-t"><b>${esc(say('ib.pk_all'))}</b><small>${esc(say('ib.pk_all_sub'))}</small></span>` +
			count +
			'</label>'
		);
	}

	// A channel is a section title rather than one more row shaped like its accounts: a tinted
	// band with the name in small capitals, how many accounts it holds, and the "tick the whole
	// channel" box on the right, away from the per-account boxes on the left.
	function pickerGroupRow(channel, name, size, tickedCount, drawLogo) {
		const hint = esc(say('ib.pk_grp_all', { channel: name }));
		const full = tickedCount === size ? ' checked' : '';
		const half = tickedCount && tickedCount < size ? ' data-half="1"' : '';
		return (
			`<label class="ib-pk-grp" title="${hint}">` +
			`<span class="ib-pk-glogo">${drawLogo(channel)}</span>` +
			`<span class="ib-pk-gname">${esc(name)}</span>` +
			`<span class="ib-pk-gn">${size}</span>` +
			`<input type="checkbox" class="ib-pk-ch" aria-label="${hint}" data-ch="${esc(channel)}"${full}${half}></label>`
		);
	}

	function pickerAccountRow(account, ticked, waiting, drawLogo) {
		const note = account.bot_name ? say('ib.pk_ai', { bot: account.bot_name }) : say('ib.pk_no_ai');
		const count = waiting ? `<span class="ib-cnt">${waiting}</span>` : '';
		return (
			`<label class="ib-pk-it${ticked ? ' on' : ''}">` +
			`<input type="checkbox" class="ib-pk-acc" data-k="${esc(account.account_key)}"${ticked ? ' checked' : ''}>` +
			`<span class="ib-pk-logo">${drawLogo(account.channel)}</span>` +
			`<span class="ib-pk-t"><b>${esc(account.label)}</b><small>${esc(note)}</small></span>` +
			count +
			'</label>'
		);
	}

	function pickerHtml(accounts, sel, you, q, logo, labelOf, icon) {
		const draw = icon || noIcon;
		const drawLogo = logo || noIcon;
		const ticked = sel || [];
		const waiting = you || {};
		const needle = lower(q);
		const all = accounts || [];
		const total = sumOf(Object.keys(waiting).map((key) => waiting[key]));
		const matches = (account) =>
			!needle || lower(account.label).includes(needle) || lower(account.bot_name).includes(needle);

		let html =
			`<div class="ib-pk-search"><span class="ib-sicon">${draw('search')}</span>` +
			`<input type="search" class="ib-pk-q" placeholder="${esc(say('ib.pk_search'))}" value="${esc(q || '')}"></div>` +
			pickerAllRow(ticked.length === 0, total, draw);

		unique(all.map((account) => account.channel)).forEach((channel) => {
			const members = all.filter((account) => account.channel === channel && matches(account));
			if (members.length === 0) return;
			const tickedCount = members.filter((account) => ticked.includes(account.account_key)).length;
			const name = labelOf ? labelOf(channel) : channel;
			html += pickerGroupRow(channel, name, members.length, tickedCount, drawLogo);
			members.forEach((account) => {
				const isTicked = ticked.includes(account.account_key);
				html += pickerAccountRow(account, isTicked, num(waiting[account.account_key]), drawLogo);
			});
		});

		const clear = ticked.length
			? `<button type="button" class="s-btn-ghost ib-pk-clear">${esc(say('ib.pk_clear'))}</button>`
			: '';
		const doneCount = ticked.length ? ' (' + ticked.length + ')' : '';
		return (
			html +
			'<div class="ib-pk-foot">' +
			`<button type="button" class="ib-link ib-pk-manage">${draw('plus')} ${esc(say('ib.pk_manage'))}</button>` +
			`<span class="ib-pk-acts">${clear}` +
			`<button type="button" class="s-btn ib-pk-done">${esc(say('ib.pk_done'))}${doneCount}</button></span></div>`
		);
	}

	// ---- Filter menu: categories on the left, the open category's options on the right ------
	// `st` is the sanitised filter state, `tags` the owner's tags; `facets` and `bots` come from
	// the list endpoint.
	function filterCats(st) {
		const state = st || {};
		const flag = (value) => (value ? 1 : 0);
		return [
			{ id: 'time', icon: 'calendar', key: 'ib.f_time', n: flag(state.when) },
			{ id: 'tagsAny', icon: 'tag', key: 'ib.f_tags_any', n: (state.tagsAny || []).length },
			{ id: 'tagsNone', icon: 'tag', key: 'ib.f_tags_none', n: (state.tagsNone || []).length },
			{ id: 'type', icon: 'users', key: 'ib.f_type', n: flag(state.type) },
			{ id: 'bot', icon: 'headset', key: 'ib.f_bot', n: flag(state.bot) },
			{ id: 'status', icon: 'mail', key: 'ib.f_status', n: flag(state.status) },
			{ id: 'last', icon: 'message-circle', key: 'ib.f_last', n: flag(state.lastBy) },
			{
				id: 'contact',
				icon: 'phone',
				key: 'ib.f_info',
				n: flag(state.contact) + flag(state.pinned),
			},
		];
	}

	function radio(name, value, cur, text) {
		const picked = String(value) === String(cur || '');
		return (
			`<label class="ib-fm-o"><input type="radio" name="${name}" data-v="${esc(value)}"${picked ? ' checked' : ''}> ` +
			`<span>${esc(text)}</span></label>`
		);
	}

	function tagOptions(state, cat, tags, tagChip) {
		const list = tags || [];
		if (list.length === 0) return `<div class="ib-fm-none">${esc(say('ib.f_no_tags'))}</div>`;
		const chosen = state[cat] || [];
		return list
			.map((tag) => {
				const ticked = chosen.includes(String(tag.id)) ? ' checked' : '';
				const face = tagChip ? tagChip(tag) : esc(tag.name);
				return `<label class="ib-fm-o"><input type="checkbox" data-tag="${esc(tag.id)}"${ticked}> ${face}</label>`;
			})
			.join('');
	}

	function botOptions(state, facets, bots) {
		let html = radio('ib-bot', '', state.bot, say('ht.f_bot_all', { n: num(facets.tong) }));
		const byName = (bots || [])
			.slice()
			.sort((a, b) => String(a.name).localeCompare(String(b.name), 'vi'));
		byName.forEach((bot) => {
			html += radio('ib-bot', bot.id, state.bot, bot.name + ' (' + num(bot.tong) + ')');
		});
		const unassigned = facets.bots && facets.bots[''];
		if (unassigned) {
			html += radio('ib-bot', '-', state.bot, say('ht.f_bot_none', { n: num(unassigned.tong) }));
		}
		return html;
	}

	// The calendar for any range comes first (a long list would hide it), then the quick
	// ranges from date-range.js.
	function timeOptions(state, draw) {
		const ranges = window.NaotaDateRange;
		const when = state.when;
		const current = when && when.preset ? when.preset : when ? 'custom' : '';
		const custom = current === 'custom';
		const caption = custom && ranges ? ranges.label(when) : say('ib.f_time_pick');
		const presets = (ranges && ranges.PRESETS) || [];
		return (
			`<button type="button" class="s-btn-ghost ib-fm-cal${custom ? ' on' : ''}">${draw('calendar')} ${esc(caption)}</button>` +
			radio('ib-time', '', current, say('dr.all')) +
			presets.map((preset) => radio('ib-time', preset, current, ranges.label({ preset }))).join('')
		);
	}

	function checkboxOption(className, ticked, text) {
		return (
			`<label class="ib-fm-o"><input type="checkbox" class="${className}"${ticked ? ' checked' : ''}> ` +
			`<span>${esc(text)}</span></label>`
		);
	}

	function categoryOptions(cat, state, facets, tags, bots, draw, tagChip) {
		switch (cat) {
			case 'tagsAny':
			case 'tagsNone':
				return tagOptions(state, cat, tags, tagChip);
			case 'type': {
				const kinds = facets.type || {};
				return (
					radio('ib-type', '', state.type, say('ht.f_type_all')) +
					radio('ib-type', 'group', state.type, say('ht.f_type_group', { n: num(kinds.group) })) +
					radio(
						'ib-type',
						'private',
						state.type,
						say('ht.f_type_private', { n: num(kinds.private) }),
					)
				);
			}
			case 'bot':
				return botOptions(state, facets, bots);
			case 'status': {
				const counts = facets.status || {};
				return (
					radio('ib-st', '', state.status, say('ht.f_st_all')) +
					radio('ib-st', 'unread', state.status, say('ht.f_st_unread', { n: num(counts.unread) })) +
					radio(
						'ib-st',
						'waiting',
						state.status,
						say('ht.f_st_wait', { n: num(counts.need_reply) }),
					) +
					radio('ib-st', 'hidden', state.status, say('ht.f_st_hidden', { n: num(counts.hidden) }))
				);
			}
			case 'time':
				return timeOptions(state, draw);
			case 'last':
				return (
					radio('ib-last', '', state.lastBy, say('ib.f_last_any')) +
					radio('ib-last', 'customer', state.lastBy, say('ib.f_last_customer')) +
					radio('ib-last', 'ai', state.lastBy, say('ib.f_last_ai')) +
					radio('ib-last', 'human', state.lastBy, say('ib.f_last_you'))
				);
			default:
				return (
					checkboxOption(
						'ib-fm-contact',
						state.contact,
						say('ht.f_st_contact', { n: num(facets.has_contact) }),
					) + checkboxOption('ib-fm-pinned', state.pinned, say('ib.f_pinned'))
				);
		}
	}

	function filterMenuHtml(st, cat, tags, facets, bots, icon, tagChip) {
		const draw = icon || noIcon;
		const state = st || {};
		const open = cat || 'time';
		const categories = filterCats(state)
			.map((entry) => {
				const count = entry.n ? `<span class="ib-fm-n">${entry.n}</span>` : '';
				return (
					`<button type="button" class="ib-fm-cat${entry.id === open ? ' on' : ''}" data-cat="${entry.id}">` +
					draw(entry.icon) +
					`<span>${esc(say(entry.key))}</span>${count}</button>`
				);
			})
			.join('');
		const options = categoryOptions(open, state, facets || {}, tags, bots, draw, tagChip);
		return (
			`<div class="ib-fm-cats"><div class="ib-fm-h">${esc(say('ib.f_title'))}</div>${categories}</div>` +
			`<div class="ib-fm-opts" data-cat="${open}">${options}</div>` +
			'<div class="ib-fm-ft">' +
			`<button type="button" class="ib-link ib-fm-clear">${esc(say('ib.f_clear'))}</button>` +
			`<button type="button" class="s-btn ib-fm-done">${esc(say('ib.f_done'))}</button></div>`
		);
	}

	const LAST_BY_CHIPS = {
		customer: 'ib.fc_last_customer',
		ai: 'ib.fc_last_ai',
		human: 'ib.fc_last_human',
	};

	// Chips for the active filters, shown under the quick filters, each with its own "x".
	// Returns [{k, v, text}].
	function activeChips(st, tags, bots) {
		const state = st || {};
		const ranges = window.NaotaDateRange;
		const chips = [];
		const add = (k, v, text) => chips.push({ k, v, text });
		const tagName = (id) => {
			const found = (tags || []).find((tag) => String(tag.id) === String(id));
			return found ? found.name : '#' + id;
		};
		if (state.when)
			add('when', '', say('ib.fc_time', { t: ranges ? ranges.label(state.when) : '' }));
		(state.tagsAny || []).forEach((id) => add('tagsAny', id, say('ib.fc_tag', { t: tagName(id) })));
		(state.tagsNone || []).forEach((id) =>
			add('tagsNone', id, say('ib.fc_notag', { t: tagName(id) })),
		);
		if (state.type) add('type', '', say(state.type === 'group' ? 'ib.fc_group' : 'ib.fc_private'));
		if (state.bot) {
			const bot = (bots || []).find((entry) => entry.id === state.bot);
			const text =
				state.bot === '-'
					? say('ib.fc_nobot')
					: say('ib.fc_bot', { bot: bot ? bot.name : state.bot });
			add('bot', '', text);
		}
		if (state.status) add('status', '', say('ib.fc_st_' + state.status));
		if (LAST_BY_CHIPS[state.lastBy]) add('lastBy', '', say(LAST_BY_CHIPS[state.lastBy]));
		if (state.contact) add('contact', '', say('ib.fc_contact'));
		if (state.pinned) add('pinned', '', say('ib.fc_pinned'));
		return chips;
	}

	// ---- "Who replies" controls of a chat -----------------------------------------------------
	const MODES = [
		['ai', 'sparkles'],
		['draft', 'pen-line'],
		['human', 'hand'],
	];
	const modeOf = (info) => (info.mode === 'human' || info.mode === 'draft' ? info.mode : 'ai');

	// `c` is the conversation with its who fields. Only the controls are returned; the sentence
	// comes from `whoSentence(c)`.
	function modeBarHtml(c, icon) {
		const draw = icon || noIcon;
		const info = c || {};
		if (info.ai_pending && !info.ai_allowed && info.bot_id) {
			return (
				`<button type="button" class="s-btn ib-allow" data-on="1">${draw('check')} ${esc(say('ib.allow'))}</button>` +
				`<button type="button" class="s-btn-ghost ib-allow" data-on="0">${esc(say('ib.dismiss'))}</button>`
			);
		}
		if (!info.bot_id) {
			if (info.who_code === 'no_bot_wanted') return '';
			return `<button type="button" class="s-btn-ghost ib-make-bot">${draw('plus')} ${esc(say('ib.make_bot'))}</button>`;
		}
		if (!info.ai_allowed) {
			return `<button type="button" class="s-btn ib-allow" data-on="1">${draw('sparkles')} ${esc(say('ib.allow_here'))}</button>`;
		}
		const active = modeOf(info);
		const label = esc(say('ib.ai_lbl'));
		const buttons = MODES.map(([mode, glyph]) => {
			const pressed = mode === active;
			return (
				`<button type="button" class="ib-m m-${mode}${pressed ? ' on' : ''}" data-m="${mode}" aria-pressed="${pressed}">` +
				draw(glyph) +
				`<span class="ib-l-long">${esc(say('ib.m_' + mode))}</span>` +
				`<span class="ib-l-short">${esc(say('ib.m_' + mode + '_s'))}</span></button>`
			);
		}).join('');
		return (
			`<span class="ib-mode-l">${label}</span>` +
			`<span class="ib-mode" role="group" aria-label="${label}">${buttons}</span>`
		);
	}

	// ---- "Who replies" on a narrow chat column (phones) -----------------------------------
	// One chip with the current mode opens a sheet that lists the three modes with a line on
	// each, then "Customer info": on a phone the Info panel has no button of its own, so the
	// chip is the single entry to the chat's settings.
	function modeChipHtml(c, icon) {
		const draw = icon || noIcon;
		const active = modeOf(c || {});
		const glyph = MODES.find((entry) => entry[0] === active)[1];
		const short = say('ib.m_' + active + '_s');
		const aria = esc(say('ib.mchip_aria', { mode: short }));
		return (
			`<button type="button" class="ib-mchip m-${active}" aria-haspopup="dialog" aria-label="${aria}">` +
			`${draw(glyph)}<span>${esc(short)}</span>${draw('chevron-down')}</button>`
		);
	}

	function modeSheetHtml(c, icon) {
		const draw = icon || noIcon;
		const active = modeOf(c || {});
		const options = MODES.map(([mode, glyph]) => {
			const picked = mode === active;
			return (
				`<button type="button" class="ib-mso m-${mode}${picked ? ' on' : ''}" role="menuitemradio" aria-checked="${picked}" data-m="${mode}">` +
				`<span class="ib-mso-ic">${draw(glyph)}</span>` +
				`<span class="ib-wm-t"><b>${esc(say('ib.m_' + mode + '_s'))}</b><small>${esc(say('ib.m_' + mode + '_d'))}</small></span>` +
				`<span class="ib-wm-ck">${picked ? draw('check') : ''}</span></button>`
			);
		}).join('');
		return (
			'<div class="ib-msheet-bg" data-close="1"></div>' +
			'<div class="ib-msheet-box" role="dialog" aria-modal="true" aria-labelledby="ibMsheetH">' +
			'<span class="ib-msheet-grip" aria-hidden="true"></span>' +
			`<h3 id="ibMsheetH">${esc(say('ib.msheet_h'))}</h3>` +
			options +
			`<button type="button" class="ib-mso-info">${draw('info')}<span>${esc(say('ib.info_t'))}</span></button></div>`
		);
	}

	// ---- Draft box: a draft written in "drafts" mode, or the answer to the owner's "A.I. reply" --
	function draftHtml(d, busy, icon) {
		const draw = icon || noIcon;
		const draft = d || {};
		const ordered = !!draft.instruction;
		// The owner's order is not repeated above the draft (on a phone it pushed the draft off
		// screen); the title only says Naota followed it, the order itself is the tooltip.
		const heading = ordered ? say('ib.dr_cmd') : say('ib.dr_ready');
		const tooltip = ordered ? ` title="${esc(draft.instruction)}"` : '';
		const off = busy ? ' disabled' : '';
		const redoIcon = draw(busy === 'redo' ? 'loader' : 'rotate-cw');
		const redoText = esc(say(busy === 'redo' ? 'ib.ai_busy' : 'ib.dr_redo'));
		const sendIcon = busy === 'send' ? draw('loader', { cls: 'ic-spin' }) : draw('send');
		// "Bot learns this" (owner 2026-11-19) is ticked by default. It shows when the draft
		// carries an order, and conversations.js reveals it once the owner rewrites the draft;
		// untick it for something that concerns one customer only.
		const learn =
			`<label class="ib-dr-learn"${ordered ? '' : ' hidden'} title="${esc(say('ib.dr_learn_t'))}">` +
			`<input type="checkbox" class="ib-dr-learn-c" checked> <span>${esc(say('ib.dr_learn'))}</span></label>`;
		return (
			'<div class="ib-draft">' +
			`<div class="ib-draft-h">${draw('sparkles')} <span${tooltip}>${esc(heading)}</span></div>` +
			`<textarea class="ib-draft-t" rows="3">${esc(draft.text || '')}</textarea>` +
			'<div class="ib-draft-a">' +
			learn +
			`<button type="button" class="s-btn-ghost ib-dr-drop"${off}>${draw('x')} ${esc(say('ib.dr_drop'))}</button>` +
			`<button type="button" class="s-btn-ghost ib-dr-redo"${off}>${redoIcon} ${redoText}</button>` +
			`<button type="button" class="s-btn ib-dr-send"${off}>${sendIcon} ${esc(say('ib.dr_send'))}</button>` +
			'</div></div>'
		);
	}

	// ---- "A.I. is writing" box, shown in the draft's place while it drafts (owner 2026-11-18) --
	// `w` is {stage, secs, slow, order}, already in words (conversations.js `aiWorkView`). The
	// stage and the seconds are repainted every second; only the stage is announced to screen
	// readers.
	function workingHtml(w, icon) {
		const draw = icon || noIcon;
		const work = w || {};
		const order = work.order
			? `<div class="ib-aiw-o">${esc(say('ib.aiw_order', { lenh: work.order }))}</div>`
			: '';
		return (
			'<div class="ib-draft ib-aiw">' +
			`<div class="ib-draft-h"><span class="ib-aiw-ic">${draw('sparkles')}</span>` +
			`<span class="ib-aiw-st" role="status" aria-live="polite">${esc(work.stage || '')}</span>` +
			`<span class="ib-aiw-s">${esc(work.secs || '')}</span></div>` +
			order +
			'<div class="ib-aiw-lines" aria-hidden="true"><span></span><span></span><span></span></div>' +
			`<div class="ib-aiw-slow"${work.slow ? '' : ' hidden'}>${esc(say('ib.aiw_slow'))}</div></div>`
		);
	}

	window.NaotaInboxV5 = {
		WHO,
		whoLabel,
		whoSentence,
		whoButtonHtml,
		whoMenuHtml,
		pickerSummary,
		pickerHtml,
		filterCats,
		filterMenuHtml,
		activeChips,
		modeBarHtml,
		modeChipHtml,
		modeSheetHtml,
		draftHtml,
		workingHtml,
	};
})();
