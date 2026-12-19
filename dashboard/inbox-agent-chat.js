/* The "Bàn với Agent" tab in the right panel of the Conversations page.

   While reading a customer's chat, the owner talks here with the agent that the chatbot speaks
   as: how to handle this customer, a message to send, a rule to learn. The layout follows the
   mockup approved for it: "Thông tin | Bàn với Agent" tabs in the panel title, a shortcut in the
   chat head, a wider panel for this tab, and reply and rule cards with their own buttons.

   Server side: server/inbox_agent_chat.py (GET/POST /conversations/<id>/agent-chat and its
   sub-routes). conversations.js owns the panel and its tabs and calls
   `NaotaInboxAgent.mount(el, conv, deps)` to draw this tab into `el`. Each discussion's state
   (messages, a running turn, unsent text) is kept here per conversation, so neither the chat's
   five-second redraw nor a tab switch loses it.

   The composer obeys the shared chat-box conventions (docs/quy-uoc-dev.md, "Khung chat"): a
   `.ib-cin textarea` so chat-list.js continues numbered lists, Enter handled by
   NaotaActs.enterSends, the mic through NaotaDictate, + and file chips borrowed from the customer
   reply box (.ib-plus, .ib-files) with uploads going to /upload like the main chat (pasted
   pictures included), and Send becoming the red Stop while the agent answers. The model and
   effort chips under the box reuse the main chat's model list and effort slider. */
(function () {
	'use strict';

	// conversation id -> discussion: { id, loaded, loading, agent, reason, sid, mode, messages, busy,
	//   stage, start, typed, err, edits: {reply card key -> owner's wording}, sending: key of the card
	//   being sent, atts: [{name, kind, size, url, path, busy, err, file}] waiting above the box,
	//   stopping: Stop pressed, stopped: last turn ended by Stop, later: messages sent as a turn was
	//   ending that no turn read (they go next), plus the partner picker fields pickOpen, pickQ,
	//   partners, partnersBrain, partnersErr, picking }
	var discussions = {};
	// A message typed while the agent works carries `steer = {id, state, body, err}`. Its state moves
	// sent -> live | after (per the server) -> read | turn, or ends as dropped (Stop) or failed.
	var STEER_NOTES = {
		sent: 'ib.ag_steer_sent',
		live: 'ib.ag_steer_live',
		after: 'ib.ag_steer_after',
		read: 'ib.ag_steer_read',
		turn: 'ib.ag_steer_turn',
		dropped: 'ib.ag_steer_dropped',
		failed: 'ib.ag_steer_failed',
	};
	var FILE_COUNT_LIMIT = 10; // same as inbox_agent_chat.MAX_FILES
	var FILE_SIZE_LIMIT = 25 * 1024 * 1024; // same as the customer reply box
	var STAGE_LABELS = {
		read: 'ib.aiw_read',
		think: 'ib.aiw_think',
		tool: 'ib.aiw_tool',
		write: 'ib.aiw_write',
	};
	// Quick chips: either send `ask` right away, or put `prefill` in the box for the owner to finish.
	var QUICK_CHIPS = [
		{ label: 'ib.ag_q1', ask: 'ib.ag_q1_t' },
		{ label: 'ib.ag_q2', ask: 'ib.ag_q2_t' },
		{ label: 'ib.ag_q3', ask: 'ib.ag_q3_t' },
		{ label: 'ib.ag_q4', prefill: 'ib.ag_q4_fill' },
	];
	var ctx = null; // helpers handed over by conversations.js on the latest mount
	var workTicker = null;

	function tr(key, vars) {
		return window.t ? window.t(key, vars) : key;
	}

	function stateOf(id) {
		if (!discussions[id]) {
			discussions[id] = {
				id: id,
				loaded: false,
				loading: false,
				messages: [],
				busy: false,
				typed: '',
				edits: {},
				sending: '',
				atts: [],
				later: [],
			};
		}
		return discussions[id];
	}

	function panelHost() {
		return ctx && ctx.host ? ctx.host() : null;
	}

	function paneOf(id) {
		var host = panelHost();
		return host ? host.querySelector('.ag-pane[data-conv="' + id + '"]') : null;
	}

	function composerOf(id) {
		var pane = paneOf(id);
		return pane ? pane.querySelector('.ib-cin textarea') : null;
	}

	function agentName(discussion) {
		return (discussion.agent || {}).name || 'Agent';
	}

	function nowSeconds() {
		return Date.now() / 1000;
	}

	// The agent's face is the avatar chosen on its Partners card, drawn by NaotaAvatar, so the owner
	// sees who they are talking to rather than the bot's icon. Before the agent is known, or without
	// the avatar drawer, it falls back to the bot's icon or the A.I. sparkles (the inbox never shows a
	// robot icon, by the owner's rule). Size 38 in the head, 24 next to each answer.
	function agentFace(id, size) {
		var agent = stateOf(id).agent;
		var avatars = window.NaotaAvatar;
		var small = size < 30 ? ' sm' : '';
		if (agent && agent.slug && avatars && avatars.html) {
			try {
				var drawn = avatars.html(
					{ slug: agent.slug, avatar: agent.avatar || undefined },
					size,
					'idle',
				);
				return '<span class="ag-ava is-face' + small + '" aria-hidden="true">' + drawn + '</span>';
			} catch (err) {
				// fall through to the icon
			}
		}
		var botIcon = agent && agent.bot_icon;
		var known = botIcon && (!window.Icons || !window.Icons.has || window.Icons.has(botIcon));
		return (
			'<span class="ag-ava' +
			small +
			'" aria-hidden="true">' +
			ctx.ic(known ? botIcon : 'sparkles') +
			'</span>'
		);
	}

	// ---------------------------------------------------------------- layout
	function ghostIconButton(classes, labelKey, iconName) {
		var label = ctx.esc(tr(labelKey));
		return (
			'<button type="button" class="s-btn-ghost ' +
			classes +
			'" title="' +
			label +
			'" aria-label="' +
			label +
			'">' +
			ctx.ic(iconName) +
			'</button>'
		);
	}

	function quickChipsHtml() {
		var chips = QUICK_CHIPS.map(function (chip, index) {
			return (
				'<button type="button" class="ag-qc" data-q="' +
				index +
				'">' +
				ctx.esc(tr(chip.label)) +
				'</button>'
			);
		});
		return (
			'<div class="ag-chips" role="group" aria-label="' +
			ctx.esc(tr('ib.ag_quick')) +
			'">' +
			chips.join('') +
			'</div>'
		);
	}

	function composerHtml() {
		var placeholder = ctx.esc(tr('ib.ag_ph'));
		return [
			'<div class="ag-compose"><div class="ib-cbox"><div class="ib-files ag-files" hidden></div><div class="ib-cin">',
			'<textarea rows="1" placeholder="' +
				placeholder +
				'" aria-label="' +
				placeholder +
				'"></textarea>',
			ghostIconButton('ib-mic ag-mic', 'ib.mic', 'mic'),
			// The + sits left of the box on a computer and left of the second row on a phone (CSS order).
			ghostIconButton('ib-plus ag-plus', 'ht.file_add', 'plus'),
			// Part of the page rather than made on demand: iOS drops a detached picker while it
			// prepares several photos.
			'<input type="file" class="ag-plus-in" hidden multiple>',
			'<button type="button" class="s-btn ht-send ib-icon-btn ag-send"></button>',
			'</div></div>',
			modeChipsHtml(),
			'</div>',
		].join('');
	}

	// Model and effort for THIS discussion, shaped like the main chat's chips. Their popovers are the
	// main chat's own (.mb-pop from NaotaModelList, .eff-pop from NaotaEffortSlider), opened above.
	function modeChipsHtml() {
		return [
			'<div class="ag-modes" hidden>',
			'<button type="button" class="ag-mode ag-mmodel" aria-haspopup="listbox" aria-expanded="false"></button>',
			'<button type="button" class="ag-mode ag-meff" aria-haspopup="dialog" aria-expanded="false"></button>',
			'<button type="button" class="ag-mode ag-call" title="' +
				ctx.esc(tr('ib.ag_call_title')) +
				'">' +
				ctx.ic('phone') +
				'<span class="ag-mode-t">' +
				ctx.esc(tr('ib.ag_call')) +
				'</span></button>',
			'<div class="mb-pop ag-mpop" role="listbox" aria-label="' +
				ctx.esc(tr('ib.ag_mode_model')) +
				'" hidden></div>',
			'<div class="eff-pop ag-epop" role="dialog" aria-label="' +
				ctx.esc(tr('ib.ag_mode_eff')) +
				'" hidden></div>',
			'</div>',
		].join('');
	}

	function mount(box, c, deps) {
		ctx = deps;
		var discussion = stateOf(c.id);
		box.setAttribute('data-conv', String(c.id));
		box.innerHTML = [
			'<div class="ag-head"></div>',
			// The partner picker lives OUTSIDE the head: the head is redrawn by the five-second
			// refresh, which must not wipe a search the owner is typing.
			'<div class="ag-pick" hidden></div>',
			'<div class="ag-msgs" aria-live="polite"></div>',
			quickChipsHtml(),
			// Call with the agent: the main chat's call bar, drawn by paintCall.
			'<div class="call-bar ag-callbar" hidden></div><div class="ag-call-heard" hidden></div>',
			composerHtml(),
			'<div class="ag-foot">' +
				ctx.ic('lock') +
				'<span>' +
				ctx.esc(tr('ib.ag_foot')) +
				'</span></div>',
		].join('');
		paintHead(c);
		paintMsgs(c.id);
		paintAtts(c.id);
		paintModes(c.id);
		paintCall();
		wire(box, c);
		// Fetched on every opening, not once per visit, so a name or face changed on the Partners
		// page meanwhile shows up. The old drawing stays until the answer arrives.
		if (!discussion.loading) load(c);
	}

	function headSubtitle(agent, c) {
		if (agent.picked) {
			var own = agent.bot_partner_name || agent.bot_partner || '';
			return (
				'<small class="ag-sub-picked">' + ctx.esc(tr('ib.ag_sub_picked', { own: own })) + '</small>'
			);
		}
		return (
			'<small>' + ctx.esc(tr('ib.ag_sub', { bot: agent.bot_name || c.bot_name || '' })) + '</small>'
		);
	}

	function paintHead(c) {
		var pane = paneOf(c.id);
		if (!pane) return;
		var discussion = stateOf(c.id);
		var agent = discussion.agent;
		var head = pane.querySelector('.ag-head');
		var info = window.NaotaInfo;
		// A turn reads the last 30 messages of the chat (CONTEXT_MESSAGES).
		var contextCount = Math.min(Number(c.message_count) || 0, 30);
		var title;
		if (agent) title = agent.name;
		else title = discussion.loaded ? tr('ib.ag_tab') : tr('common.loading');
		var parts = [
			agentFace(c.id, 38),
			'<span class="ag-tt"><b>' +
				ctx.esc(title) +
				'</b>' +
				(agent ? headSubtitle(agent, c) : '') +
				'</span>',
			info ? info.btn(tr('info.more')) : '',
		];
		if (agent) {
			// Switch the partner for THIS chat only; the bot keeps its own partner for everyone else.
			var swapLabel = ctx.esc(tr('ib.ag_swap_aria'));
			parts.push(
				'<button type="button" class="s-btn-ghost ag-swap" aria-expanded="' +
					(discussion.pickOpen ? 'true' : 'false') +
					'" aria-label="' +
					swapLabel +
					'" title="' +
					swapLabel +
					'">' +
					ctx.ic('arrow-right-left') +
					'<span>' +
					ctx.esc(tr('ib.ag_swap')) +
					'</span></button>',
			);
		}
		if (agent && discussion.sid)
			parts.push(ghostIconButton('ag-ws', 'ib.ag_open_ws', 'external-link'));
		parts.push(info ? info.body(ctx.esc(tr('ib.ag_info'))) : '');
		if (agent) {
			parts.push(
				'<div class="ag-ctx">' +
					ctx.ic('circle-check') +
					'<span>' +
					ctx.esc(tr('ib.ag_ctx', { n: contextCount })) +
					'</span></div>',
			);
		}
		var html = parts.join('');
		// Called on every five-second redraw: an unchanged head is left alone so the face keeps
		// blinking and an open (i) stays open.
		if (head._drawn !== html) {
			head._drawn = html;
			head.innerHTML = html;
		}
		var workspaceButton = head.querySelector('.ag-ws');
		if (workspaceButton) {
			workspaceButton.onclick = function () {
				openPartners(agent.slug, discussion.sid);
			};
		}
		var swapButton = head.querySelector('.ag-swap');
		if (swapButton) {
			swapButton.onclick = function () {
				if (discussion.pickOpen) closePick(c);
				else openPick(c);
			};
		}
	}

	// ---------------------------------------------------------------- partner for this chat
	// Same search-and-tap list as the partner section of the bot form (chatbots.js drawAgResults):
	// face, name, role, and nothing changes until a row is tapped. When the chat already has its own
	// partner, the first row returns it to the bot's partner.
	function partnerItems(discussion) {
		return (discussion.partners || []).map(function (partner) {
			return {
				value: partner.slug,
				name: partner.name || partner.slug,
				desc: partner.role || '',
				avatar: partner.avatar,
			};
		});
	}

	function partnerFace(item, size) {
		var avatars = window.NaotaAvatar;
		if (avatars && avatars.html) {
			try {
				var drawn = avatars.html(
					{ slug: item.value, avatar: item.avatar || undefined },
					size,
					'idle',
				);
				return '<span class="ag-pick-face" aria-hidden="true">' + drawn + '</span>';
			} catch (err) {
				// fall through to the initial
			}
		}
		var initial = String(item.name || '?')
			.charAt(0)
			.toUpperCase();
		return '<span class="cb-nl-av" aria-hidden="true">' + ctx.esc(initial) + '</span>';
	}

	function pickerShellHtml(agent) {
		var findLabel = ctx.esc(tr('cb2.ag_find_ph'));
		var own = agent.bot_partner_name || agent.bot_partner || '';
		return [
			'<div class="cb-nl-find">',
			'<div class="cb-nl-bar">' + ctx.ic('search'),
			'<input type="text" class="cb-nl-q ag-pick-q" autocomplete="off" placeholder="' +
				findLabel +
				'" aria-label="' +
				findLabel +
				'">',
			'<button type="button" class="cb-nl-close ag-pick-x" aria-label="' +
				ctx.esc(tr('common.close')) +
				'">' +
				ctx.ic('x') +
				'</button>',
			'</div>',
			'<div class="ag-pick-note">' + ctx.esc(tr('ib.ag_pick_note', { own: own })) + '</div>',
			'<div class="cb-nl-res ag-pick-res" role="list"></div>',
			'</div>',
		].join('');
	}

	function paintPick(c) {
		var pane = paneOf(c.id);
		if (!pane) return;
		var discussion = stateOf(c.id);
		var picker = pane.querySelector('.ag-pick');
		if (!picker) return;
		if (!discussion.pickOpen) {
			picker.hidden = true;
			picker.innerHTML = '';
			return;
		}
		picker.hidden = false;
		if (!picker.querySelector('.ag-pick-q')) {
			picker.innerHTML = pickerShellHtml(discussion.agent || {});
			var query = picker.querySelector('.ag-pick-q');
			query.value = discussion.pickQ || '';
			query.oninput = function () {
				discussion.pickQ = query.value;
				paintPickRows(c);
			};
			query.onkeydown = function (ev) {
				if (ev.key === 'Escape') {
					ev.preventDefault();
					closePick(c);
					return;
				}
				if (ev.key !== 'Enter') return;
				ev.preventDefault();
				var firstHit = picker.querySelector('.ag-pick-hit');
				if (firstHit) firstHit.click();
			};
			picker.querySelector('.ag-pick-x').onclick = function () {
				closePick(c);
			};
			setTimeout(function () {
				try {
					query.focus();
				} catch (err) {
					// not critical, carry on
				}
			}, 0);
		}
		paintPickRows(c);
	}

	function pickerNotice(text) {
		return '<div class="cb-nl-empty">' + ctx.esc(text) + '</div>';
	}

	function pickRowHtml(slug, extraClass, leading, name, detail) {
		return (
			'<div role="listitem"><button type="button" class="cb-nl-hit ag-pick-hit' +
			extraClass +
			'" data-slug="' +
			ctx.esc(slug) +
			'">' +
			leading +
			'<span class="cb-nl-who"><span class="cb-nl-name">' +
			ctx.esc(name) +
			'</span>' +
			(detail ? '<small>' + ctx.esc(detail) + '</small>' : '') +
			'</span></button></div>'
		);
	}

	function paintPickRows(c) {
		var pane = paneOf(c.id);
		var discussion = stateOf(c.id);
		var agent = discussion.agent || {};
		var results = pane && pane.querySelector('.ag-pick-res');
		if (!results) return;
		if (discussion.partnersErr) {
			results.innerHTML = pickerNotice(discussion.partnersErr);
			return;
		}
		if (!discussion.partners) {
			results.innerHTML = pickerNotice(tr('common.loading'));
			return;
		}
		var picker = window.NaotaAgentPicker;
		var query = discussion.pickQ || '';
		var others = partnerItems(discussion).filter(function (item) {
			return item.value !== agent.slug;
		});
		var matches = picker && picker.filterItems ? picker.filterItems(others, query) : others;
		var rows = [];
		if (agent.picked && agent.bot_partner && !query.trim()) {
			var undoIcon = '<span class="cb-nl-plus" aria-hidden="true">' + ctx.ic('undo-2') + '</span>';
			rows.push(
				pickRowHtml(
					'',
					' ag-pick-back',
					undoIcon,
					tr('ib.ag_pick_back'),
					agent.bot_partner_name || agent.bot_partner,
				),
			);
			matches = matches.filter(function (item) {
				return item.value !== agent.bot_partner;
			});
		}
		matches.forEach(function (item) {
			rows.push(pickRowHtml(item.value, '', partnerFace(item, 36), item.name, item.desc));
		});
		if (rows.length === 0) {
			var trimmed = query.trim();
			results.innerHTML = pickerNotice(
				trimmed ? tr('cb2.ag_none_q', { q: trimmed }) : tr('ib.ag_pick_none'),
			);
			return;
		}
		results.innerHTML = rows.join('');
		results.querySelectorAll('.ag-pick-hit').forEach(function (button) {
			button.onclick = function () {
				pickPartner(c, button.getAttribute('data-slug') || '');
			};
		});
	}

	async function openPick(c) {
		var discussion = stateOf(c.id);
		var agent = discussion.agent;
		if (!agent) return;
		discussion.pickOpen = true;
		discussion.pickQ = '';
		paintHead(c);
		paintPick(c);
		if (discussion.partners && discussion.partnersBrain === agent.brain) return;
		discussion.partners = null;
		discussion.partnersErr = '';
		try {
			var listing = await ctx.api(
				'/agents?brain=' + encodeURIComponent(agent.brain || 'brain') + '&prompt=0',
			);
			discussion.partners = listing.agents || [];
			discussion.partnersBrain = agent.brain;
		} catch (err) {
			discussion.partnersErr = err.message || String(err);
		}
		if (discussion.pickOpen) paintPickRows(c);
	}

	function closePick(c) {
		var discussion = stateOf(c.id);
		discussion.pickOpen = false;
		discussion.pickQ = '';
		paintPick(c);
		paintHead(c);
	}

	// Server answer shared by load and the partner switch: who answers and the discussion so far.
	function takeAgent(discussion, answer) {
		discussion.agent = answer.agent || null;
		discussion.reason = answer.agent ? '' : answer.reason || 'no_agent';
		discussion.sid = answer.session_id || '';
	}

	async function pickPartner(c, slug) {
		var discussion = stateOf(c.id);
		if (discussion.picking) return;
		if (discussion.busy) {
			ctx.toast(tr('ib.ag_pick_busy'));
			return;
		}
		discussion.picking = true;
		var answer;
		try {
			answer = await ctx.api('/conversations/' + c.id + '/partner', {
				method: 'POST',
				body: ctx.fd({ slug: slug }),
			});
		} catch (err) {
			discussion.picking = false;
			ctx.toast(tr('ib.ag_pick_fail') + ' ' + (err.message || ''));
			return;
		}
		discussion.picking = false;
		// The answer describes the panel as it now stands: the new partner and its own discussion
		// about this customer.
		takeAgent(discussion, answer);
		discussion.messages = answer.messages || [];
		closePick(c);
		paintMsgs(c.id);
		if (discussion.agent) {
			var doneKey = slug ? 'ib.ag_pick_done' : 'ib.ag_pick_back_done';
			ctx.toast(tr(doneKey, { name: discussion.agent.name }));
		}
	}

	// ---------------------------------------------------------------- message parts
	function cardAttrs(kind, messageIndex, partIndex) {
		return (
			'<div class="ag-card ' +
			kind +
			'" data-mi="' +
			messageIndex +
			'" data-pi="' +
			partIndex +
			'">'
		);
	}

	// A message meant for the customer. It is edited inside the card and sent from it, without a
	// detour through the reply box. Once sent the card stays, faded, showing what went out.
	function replyCardHtml(part, partIndex, messageIndex, c) {
		var discussion = stateOf(c.id);
		var key = part.key || '';
		// On a comment thread Send answers publicly under the comment, and the card says so.
		var isPublic = !!(ctx.isPublic && ctx.isPublic(c));
		var head =
			'<div class="ag-card-h">' +
			ctx.ic('reply') +
			'<span>' +
			ctx.esc(tr('ib.ag_reply_h')) +
			'</span></div>';
		if (part.state === 'sent') {
			var when = part.sent_at ? ' · ' + ctx.esc(ctx.time(part.sent_at)) : '';
			return (
				cardAttrs('ag-reply sent', messageIndex, partIndex) +
				head +
				'<p class="ag-q">' +
				ctx.esc(part.sent_text || part.text) +
				'</p><div class="ag-sent">' +
				ctx.ic('circle-check') +
				'<span>' +
				ctx.esc(tr(isPublic ? 'ib.ag_sent_pub' : 'ib.ag_sent')) +
				when +
				'</span></div></div>'
			);
		}
		var hasEdit = key && discussion.edits && discussion.edits[key] != null;
		var wording = hasEdit ? discussion.edits[key] : part.text;
		var sendingNow = !!(key && discussion.sending === key);
		var sendLabel = sendingNow ? 'ib.ag_sending' : isPublic ? 'ib.ag_send_pub' : 'ib.ag_send';
		return (
			cardAttrs('ag-reply', messageIndex, partIndex) +
			head +
			'<textarea class="ag-q ag-edit" rows="2" aria-label="' +
			ctx.esc(tr('ib.ag_edit')) +
			'"' +
			(sendingNow ? ' disabled' : '') +
			'>' +
			ctx.esc(wording) +
			'</textarea><div class="ag-acts"><button type="button" class="s-btn ag-sendc"' +
			(sendingNow || !key ? ' disabled' : '') +
			'>' +
			(sendingNow ? ctx.ic('loader', { cls: 'ic-spin' }) : ctx.ic('send')) +
			'<span>' +
			ctx.esc(tr(sendLabel)) +
			'</span></button><button type="button" class="s-btn-ghost ag-copy">' +
			ctx.ic('copy') +
			'<span>' +
			ctx.esc(tr('ib.ag_copy')) +
			'</span></button></div></div>'
		);
	}

	function undoLink() {
		return (
			'<button type="button" class="ag-link ag-undo">' + ctx.esc(tr('ib.ag_undo')) + '</button>'
		);
	}

	function scopeOption(groupName, value, titleKey, detailKey, checked) {
		return (
			'<label><input type="radio" name="' +
			groupName +
			'" value="' +
			value +
			'"' +
			(checked ? ' checked' : '') +
			'><span><b>' +
			ctx.esc(tr(titleKey)) +
			'</b><small>' +
			ctx.esc(tr(detailKey)) +
			'</small></span></label>'
		);
	}

	function ruleCardHtml(part, partIndex, messageIndex, c) {
		var groupName = 'ag-sc-' + c.id + '-' + messageIndex + '-' + partIndex;
		var footer;
		if (part.state === 'saved') {
			var savedText =
				part.where === 'one'
					? tr('ib.ag_saved_one')
					: tr('ib.ag_saved_all', { name: (stateOf(c.id).agent || {}).name || 'Agent' });
			footer =
				'<div class="ag-saved">' +
				ctx.ic('circle-check') +
				'<span>' +
				ctx.esc(savedText) +
				'</span>' +
				undoLink() +
				'</div>';
		} else if (part.state === 'dropped') {
			footer =
				'<div class="ag-saved off"><span>' +
				ctx.esc(tr('ib.ag_dropped')) +
				'</span>' +
				undoLink() +
				'</div>';
		} else {
			footer =
				'<fieldset class="ag-scope"><legend>' +
				ctx.esc(tr('ib.ag_scope')) +
				'</legend>' +
				scopeOption(groupName, 'all', 'ib.ag_all', 'ib.ag_all_d', true) +
				scopeOption(groupName, 'one', 'ib.ag_one', 'ib.ag_one_d', false) +
				'</fieldset><div class="ag-acts"><button type="button" class="s-btn ag-save">' +
				ctx.ic('check') +
				'<span>' +
				ctx.esc(tr('ib.ag_save')) +
				'</span></button><button type="button" class="s-btn-ghost ag-drop"><span>' +
				ctx.esc(tr('ib.ag_drop')) +
				'</span></button></div>';
		}
		return (
			cardAttrs('ag-rule', messageIndex, partIndex) +
			'<div class="ag-card-h">' +
			ctx.ic('lightbulb') +
			'<span>' +
			ctx.esc(tr('ib.ag_rule_h')) +
			'</span></div><p class="ag-q">' +
			ctx.esc(part.text) +
			'</p>' +
			footer +
			'</div>'
		);
	}

	function textPartHtml(part) {
		var source = part.text || '';
		var html;
		try {
			html = window.mdToHtml ? window.mdToHtml(source, '') : ctx.esc(source);
		} catch (err) {
			html = ctx.esc(source);
		}
		return '<div class="ag-text">' + html + '</div>';
	}

	function partHtml(part, partIndex, messageIndex, c) {
		if (part.type === 'reply') return replyCardHtml(part, partIndex, messageIndex, c);
		if (part.type === 'rule') return ruleCardHtml(part, partIndex, messageIndex, c);
		return textPartHtml(part);
	}

	function stampHtml(ts) {
		return ts ? '<time>' + ctx.esc(ctx.time(ts)) + '</time>' : '';
	}

	function ownerMessageHtml(message) {
		var steer = message.steer;
		var noteKey = steer && STEER_NOTES[steer.state];
		return (
			'<div class="ag-m me' +
			(steer ? ' is-steer' : '') +
			'">' +
			filesSentHtml(message.files) +
			(message.text ? '<div class="ag-bub">' + ctx.esc(message.text) + '</div>' : '') +
			stampHtml(message.ts) +
			(noteKey
				? '<div class="ag-steer-note">' + ctx.esc(tr(noteKey, { err: steer.err || '' })) + '</div>'
				: '') +
			'</div>'
		);
	}

	function msgHtml(message, messageIndex, c) {
		if (message.role === 'user') return ownerMessageHtml(message);
		var agent = stateOf(c.id).agent || {};
		var parts =
			message.parts && message.parts.length
				? message.parts
				: [{ type: 'text', text: message.text || '' }];
		var body = parts
			.map(function (part, partIndex) {
				return partHtml(part, partIndex, messageIndex, c);
			})
			.join('');
		return (
			'<div class="ag-m ag"><div class="ag-who">' +
			agentFace(c.id, 24) +
			'<b>' +
			ctx.esc(agent.name || 'Agent') +
			'</b>' +
			stampHtml(message.ts) +
			'</div><div class="ag-body">' +
			body +
			'</div></div>'
		);
	}

	// Files on a message the owner sent: pictures as thumbnails opening full size, the rest as chips.
	function filesSentHtml(files) {
		if (!files || !files.length) return '';
		var items = files.map(function (file) {
			var url = String(file.url || '');
			var name = ctx.esc(file.name);
			if (file.kind === 'image' && url) {
				return (
					'<a class="ag-mimg" href="' +
					ctx.esc(url) +
					'" target="_blank" rel="noopener" title="' +
					name +
					'"><img src="' +
					ctx.esc(url) +
					'" alt="' +
					name +
					'" loading="lazy"></a>'
				);
			}
			return (
				'<span class="ag-mfile" title="' +
				name +
				'">' +
				ctx.ic('paperclip') +
				'<span>' +
				name +
				'</span></span>'
			);
		});
		return '<div class="ag-mfiles">' + items.join('') + '</div>';
	}

	function workStage(discussion) {
		return tr(STAGE_LABELS[discussion.stage] || 'ib.aiw_read');
	}

	function workSecs(discussion) {
		var startedAt = discussion.start || Date.now();
		var seconds = Math.floor((Date.now() - startedAt) / 1000);
		return tr('ib.aiw_secs', { n: Math.max(0, seconds) });
	}

	function workHtml(discussion) {
		return (
			'<div class="ag-m ag ag-work"><div class="ag-who">' +
			agentFace(discussion.id, 24) +
			'<b>' +
			ctx.esc(agentName(discussion)) +
			'</b></div><div class="ag-body ag-working"><span class="ag-dots"><i></i><i></i><i></i></span>' +
			'<span class="ag-stage">' +
			ctx.esc(workStage(discussion)) +
			'</span><small>' +
			ctx.esc(workSecs(discussion)) +
			'</small></div></div>'
		);
	}

	function listBodyHtml(discussion, c) {
		if (!discussion.loaded)
			return '<div class="ag-empty">' + ctx.esc(tr('common.loading')) + '</div>';
		if (discussion.reason) {
			var reasonKey = discussion.reason === 'no_bot' ? 'ib.ag_no_bot' : 'ib.ag_no_agent';
			return (
				'<div class="ag-empty">' + ctx.esc(tr(reasonKey, { bot: c.bot_name || '' })) + '</div>'
			);
		}
		if (!discussion.messages.length && !discussion.busy) {
			return (
				'<div class="ag-empty">' +
				ctx.ic('messages-square') +
				'<span>' +
				ctx.esc(tr('ib.ag_empty')) +
				'</span></div>'
			);
		}
		return discussion.messages
			.map(function (message, index) {
				return msgHtml(message, index, c);
			})
			.join('');
	}

	function isCardEditor(node) {
		return !!(node && node.classList && node.classList.contains('ag-edit'));
	}

	// Remember which reply card holds the caret, so a redraw can put it back.
	function rememberEditor(list) {
		var active = document.activeElement;
		if (!isCardEditor(active) || !list.contains(active)) return null;
		var card = active.closest('.ag-card');
		if (!card) return { range: null, selector: '' };
		return {
			range: [active.selectionStart, active.selectionEnd],
			selector:
				'.ag-card[data-mi="' +
				card.getAttribute('data-mi') +
				'"][data-pi="' +
				card.getAttribute('data-pi') +
				'"] .ag-edit',
		};
	}

	function restoreEditor(list, saved) {
		var editor = saved && saved.selector && list.querySelector(saved.selector);
		if (!editor) return;
		try {
			editor.focus({ preventScroll: true });
			editor.setSelectionRange(saved.range[0], saved.range[1]);
		} catch (err) {
			// not critical, carry on
		}
	}

	function paintMsgs(id) {
		var pane = paneOf(id);
		if (!pane) return;
		var discussion = stateOf(id);
		var c = ctx.conv(id) || { id: id };
		var list = pane.querySelector('.ag-msgs');
		var wasAtEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
		var html = listBodyHtml(discussion, c);
		if (discussion.busy) html += workHtml(discussion);
		if (discussion.stopped && !discussion.busy) {
			html +=
				'<div class="ag-stopped">' +
				ctx.ic('square') +
				'<span>' +
				ctx.esc(tr('ib.ag_stopped')) +
				'</span></div>';
		}
		if (discussion.err) {
			html +=
				'<div class="ag-err">' +
				ctx.ic('triangle-alert') +
				'<span>' +
				ctx.esc(tr('ib.ag_err', { err: discussion.err })) +
				'</span></div>';
		}
		// A card being edited keeps its caret when an answer arrives and the list is redrawn.
		var editing = rememberEditor(list);
		list.innerHTML = html;
		list.querySelectorAll('.ag-edit').forEach(grow);
		restoreEditor(list, editing);
		if (wasAtEnd || discussion.busy) list.scrollTop = list.scrollHeight;
		var unavailable = !!discussion.reason || !discussion.loaded;
		pane.querySelectorAll('.ag-qc, .ag-mic, .ag-plus').forEach(function (button) {
			var chipWhileBusy = discussion.busy && button.classList.contains('ag-qc');
			button.disabled = unavailable || chipWhileBusy;
		});
		var box = pane.querySelector('.ib-cin textarea');
		if (box) box.disabled = unavailable;
		paintSend(id);
	}

	// One button for Send and Stop (the main chat's red stop), so both never show together. While the
	// agent works, text or a file in the box turns Stop back into Send, which adds them to the work in
	// progress; clearing the box brings Stop back (app.js updateStopBtn follows the same rule).
	function hasDraft(id) {
		var box = composerOf(id);
		var typed = !!(box && box.value.trim());
		return (
			typed ||
			stateOf(id).atts.some(function (att) {
				return att.path || att.busy;
			})
		);
	}

	function paintSend(id) {
		var pane = paneOf(id);
		var discussion = stateOf(id);
		var button = pane && pane.querySelector('.ag-send');
		if (!button) return;
		var addsToTurn = !!discussion.busy && !discussion.stopping && hasDraft(id);
		var stop = !!discussion.busy && !addsToTurn;
		var labelKey;
		if (stop) labelKey = discussion.stopping ? 'ib.ag_stopping' : 'ib.ag_stop';
		else labelKey = addsToTurn ? 'ib.ag_steer_send' : 'ht.gui';
		var signature =
			(stop ? 'stop' : addsToTurn ? 'more' : 'send') + (discussion.stopping ? '1' : '');
		if (button._sig !== signature) {
			button._sig = signature;
			button.innerHTML = stop ? ctx.ic('square') : ctx.ic('send');
			button.title = tr(labelKey);
			button.setAttribute('aria-label', tr(labelKey));
			button.classList.toggle('is-stop', stop);
		}
		button.disabled = !!discussion.reason || !discussion.loaded || !!discussion.stopping;
	}

	// ---------------------------------------------------------------- model and effort
	// The two chips under the box. A pick applies from this discussion's next turn and nowhere else:
	// the agent's settings, its bot's replies to customers and the main chat are untouched (server:
	// inbox_agent_chat.set_mode). `mode` = {provider, model, reasoning, own_model, own_effort}.
	var providerCache = { list: null, at: 0, pending: null };

	function providers() {
		if (providerCache.list && Date.now() - providerCache.at < 60000)
			return Promise.resolve(providerCache.list);
		if (providerCache.pending) return providerCache.pending;
		providerCache.pending = ctx
			.api('/providers')
			.then(function (answer) {
				providerCache.list = (answer && answer.providers) || [];
				providerCache.at = Date.now();
				return providerCache.list;
			})
			.catch(function () {
				return providerCache.list || [];
			})
			.then(function (list) {
				providerCache.pending = null;
				return list;
			});
		return providerCache.pending;
	}

	function provLabel(providerId) {
		var match = (providerCache.list || []).find(function (item) {
			return item.id === providerId;
		});
		var label = (match && match.label) || providerId || '';
		return String(label).replace(/\s*\(.*\)\s*$/, '');
	}

	function pretty(modelId) {
		var bar = window.NaotaModelBar;
		try {
			return bar && bar.prettyModel ? bar.prettyModel(modelId) : String(modelId || '');
		} catch (err) {
			return String(modelId || '');
		}
	}

	function effortSlider() {
		return window.NaotaEffortSlider;
	}

	function levelKey(level) {
		var slider = effortSlider();
		return (slider && slider.LABEL_KEY[level]) || 'eff.high';
	}

	// The level a turn actually runs at: an Antigravity model names it, and the slider is locked to it.
	function shownLevel(mode) {
		var slider = effortSlider();
		if (slider && slider.isLocked(mode.provider, mode.model)) {
			return slider.lockedLevel(mode.model) || mode.reasoning || 'high';
		}
		return mode.reasoning || 'high';
	}

	function chipInner(iconName, text) {
		return (
			ctx.ic(iconName) +
			'<span class="ag-mode-t">' +
			ctx.esc(text) +
			'</span>' +
			ctx.ic('chevron-down', { cls: 'ag-mode-c' })
		);
	}

	function paintModes(id) {
		var pane = paneOf(id);
		var discussion = stateOf(id);
		var row = pane && pane.querySelector('.ag-modes');
		if (!row) return;
		var mode = discussion.mode;
		row.hidden = !discussion.loaded || !!discussion.reason;
		var modelChip = row.querySelector('.ag-mmodel');
		var effortChip = row.querySelector('.ag-meff');
		var noProvider = !mode || !mode.provider;
		modelChip.hidden = noProvider;
		effortChip.hidden = noProvider;
		if (row.hidden || noProvider) {
			if (openPopover && openPopover.id === id) closeModes();
			return;
		}
		var modelName = mode.model ? pretty(mode.model) : provLabel(mode.provider);
		var levelText = tr(levelKey(shownLevel(mode)));
		modelChip.innerHTML = chipInner('cpu', modelName);
		effortChip.innerHTML = chipInner('brain', levelText);
		modelChip.classList.toggle('is-own', !!mode.own_model);
		effortChip.classList.toggle('is-own', !!mode.own_effort);
		var fullName = provLabel(mode.provider) + (mode.model ? ' · ' + mode.model : '');
		modelChip.title = tr(mode.own_model ? 'ib.ag_mode_model_own' : 'ib.ag_mode_model_agent', {
			name: fullName,
		});
		effortChip.title = tr(mode.own_effort ? 'ib.ag_mode_eff_own' : 'ib.ag_mode_eff_agent');
		modelChip.setAttribute('aria-label', tr('ib.ag_mode_model') + ': ' + modelName);
		effortChip.setAttribute('aria-label', tr('ib.ag_mode_eff') + ': ' + levelText);
	}

	var openPopover = null; // {id, kind: 'model' | 'eff', slider?, timer?, flush?} currently shown

	function closeModes() {
		var current = openPopover;
		if (!current) return;
		openPopover = null;
		if (current.slider) {
			try {
				current.slider.destroy();
			} catch (err) {
				// not critical, carry on
			}
		}
		if (current.timer) {
			clearTimeout(current.timer);
			current.flush();
		}
		var pane = paneOf(current.id);
		if (!pane) return;
		pane.querySelectorAll('.ag-mpop, .ag-epop').forEach(function (popover) {
			popover.hidden = true;
			popover.innerHTML = '';
		});
		pane.querySelectorAll('.ag-mode').forEach(function (chip) {
			chip.setAttribute('aria-expanded', 'false');
		});
	}

	function popoverChip() {
		var pane = openPopover && paneOf(openPopover.id);
		if (!pane) return null;
		return pane.querySelector(openPopover.kind === 'model' ? '.ag-mmodel' : '.ag-meff');
	}

	// A tap outside the chip row, or Escape, closes the popover. One listener serves every pane.
	document.addEventListener(
		'pointerdown',
		function (ev) {
			if (!openPopover) return;
			var pane = paneOf(openPopover.id);
			var row = pane && pane.querySelector('.ag-modes');
			if (!row || !row.contains(ev.target)) closeModes();
		},
		true,
	);
	document.addEventListener('keydown', function (ev) {
		if (ev.key !== 'Escape' || !openPopover) return;
		var chip = popoverChip();
		closeModes();
		if (chip) chip.focus();
	});

	function isOpenPopover(id, kind) {
		return !!openPopover && openPopover.id === id && openPopover.kind === kind;
	}

	function openModel(c) {
		var wasOpen = isOpenPopover(c.id, 'model');
		closeModes();
		if (wasOpen || !window.NaotaModelList) return;
		var pane = paneOf(c.id);
		var popover = pane && pane.querySelector('.ag-mpop');
		var chip = pane && pane.querySelector('.ag-mmodel');
		if (!popover) return;
		var discussion = stateOf(c.id);
		var token = { id: c.id, kind: 'model' };
		var view = { expanded: (discussion.mode || {}).provider || '', filter: '' };
		var searchId = 'agMSearch' + c.id;
		openPopover = token;
		popover.hidden = false;
		chip.setAttribute('aria-expanded', 'true');
		var render = async function () {
			var mode = stateOf(c.id).mode || {};
			var options = {
				providers: await providers(),
				connectedOnly: true,
				expanded: view.expanded,
				filter: view.filter,
				noWait: true,
				selected: { provider: mode.provider, model: mode.model },
				searchId: searchId,
				short: pretty,
			};
			var listHtml = await window.NaotaModelList.render(options);
			if (openPopover !== token) return;
			var searching = document.activeElement && document.activeElement.id === searchId;
			// First row returns to the agent's own model; only shown once this discussion picked one.
			var followRow = mode.own_model
				? '<button type="button" class="mb-follow" data-follow="1">' +
					ctx.ic('rotate-cw') +
					' ' +
					ctx.esc(
						tr('ib.ag_mode_follow', {
							name: (discussion.agent && discussion.agent.name) || 'Agent',
						}),
					) +
					'</button>'
				: '';
			popover.innerHTML = followRow + listHtml;
			var search = popover.querySelector('#' + searchId);
			if (search) {
				search.oninput = function () {
					view.filter = search.value;
					render();
				};
				if (searching) {
					search.focus();
					search.setSelectionRange(search.value.length, search.value.length);
				}
			}
			if (options.cho.length) {
				Promise.all(options.cho).then(function () {
					if (openPopover === token) render();
				});
			}
		};
		popover.onclick = function (ev) {
			var target = ev.target;
			if (target.closest('[data-goto]')) {
				closeModes();
				goModels();
				return;
			}
			if (target.closest('[data-follow]')) {
				closeModes();
				setMode(c, { provider: '' });
				return;
			}
			var item = target.closest('.mb-item[data-model]');
			if (item) {
				closeModes();
				setMode(c, {
					provider: item.getAttribute('data-prov'),
					model: item.getAttribute('data-model'),
				});
				return;
			}
			var group = target.closest('.mb-prov[data-prov]');
			var groupId = group && group.getAttribute('data-prov');
			if (groupId) {
				view.expanded = view.expanded === groupId ? '' : groupId;
				render();
			}
		};
		render();
	}

	function openEffort(c) {
		var wasOpen = isOpenPopover(c.id, 'eff');
		closeModes();
		var slider = effortSlider();
		if (wasOpen || !slider || !slider.mount) return;
		var pane = paneOf(c.id);
		var popover = pane && pane.querySelector('.ag-epop');
		var chip = pane && pane.querySelector('.ag-meff');
		var mode = stateOf(c.id).mode;
		if (!popover || !mode) return;
		var locked = slider.isLocked(mode.provider, mode.model);
		var token = { id: c.id, kind: 'eff', want: '' };
		// The slider reports every stop it crosses while dragged; only where it comes to rest is saved.
		token.flush = function () {
			token.timer = 0;
			if (!token.want) return;
			var level = token.want;
			token.want = '';
			setMode(c, { reasoning: level });
		};
		openPopover = token;
		popover.hidden = false;
		chip.setAttribute('aria-expanded', 'true');
		var holder = document.createElement('div');
		popover.innerHTML = '';
		popover.appendChild(holder);
		token.slider = slider.mount(holder, {
			value: mode.reasoning || 'high',
			locked: locked,
			lockedValue: locked ? slider.lockedLevel(mode.model) : '',
			onChange: function (level) {
				var discussion = stateOf(c.id);
				if (discussion.mode) {
					discussion.mode.reasoning = level;
					discussion.mode.own_effort = true;
					paintModes(c.id);
				}
				token.want = level;
				if (token.timer) clearTimeout(token.timer);
				token.timer = setTimeout(token.flush, 350);
			},
		});
		if (mode.own_effort && !locked) {
			var followButton = document.createElement('button');
			followButton.type = 'button';
			followButton.className = 'mb-follow ag-eff-back';
			followButton.innerHTML = ctx.ic('rotate-cw') + ' ' + ctx.esc(tr('ib.ag_mode_follow_eff'));
			followButton.onclick = function () {
				token.want = '';
				closeModes();
				setMode(c, { reasoning: '' });
			};
			popover.appendChild(followButton);
		}
		if (token.slider && token.slider.focus) token.slider.focus();
	}

	// The list's "Add a key on the Models page" link opens the page where providers are connected.
	function goModels() {
		try {
			if (window.NaotaNav && window.NaotaNav.go) window.NaotaNav.go('models');
			else if (window.Alpine) window.Alpine.store('nav').go('models');
		} catch (err) {
			// not critical, carry on
		}
	}

	// Turn a chip pick into the request body. An empty value returns that part to the agent's own
	// setting, sent as `follow`.
	function modeRequest(change) {
		var request = {};
		var follow = [];
		if (change.provider != null) {
			if (change.provider) {
				request.provider = change.provider;
				request.model = change.model || '';
			} else {
				follow.push('model');
			}
		}
		if (change.reasoning != null) {
			if (change.reasoning) request.reasoning = change.reasoning;
			else follow.push('effort');
		}
		if (follow.length) request.follow = follow.join(',');
		return request;
	}

	async function setMode(c, change) {
		var discussion = stateOf(c.id);
		var request = modeRequest(change);
		if (discussion.mode && change.provider) {
			discussion.mode.provider = change.provider;
			discussion.mode.model = change.model || '';
			discussion.mode.own_model = true;
		}
		paintModes(c.id);
		var chatUrl = '/conversations/' + c.id + '/agent-chat';
		try {
			var answer = await ctx.api(chatUrl + '/mode', { method: 'POST', body: ctx.fd(request) });
			if (answer && answer.mode) discussion.mode = answer.mode;
		} catch (err) {
			ctx.toast(tr('ib.ag_mode_failed', { err: err.message }));
			try {
				var fresh = await ctx.api(chatUrl);
				discussion.mode = fresh.mode || discussion.mode;
			} catch (ignored) {
				// not critical, carry on
			}
		}
		paintModes(c.id);
	}

	// ---------------------------------------------------------------- files waiting above the box
	function attachmentChipHtml(att, index) {
		var removeLabel = ctx.esc(tr('ht.file_remove'));
		var preview;
		if (att.kind === 'image' && att.url) {
			preview = '<img src="' + ctx.esc(att.url) + '" alt="">';
		} else {
			preview =
				'<span class="ib-file-ico">' +
				ctx.ic(att.err ? 'triangle-alert' : 'paperclip') +
				'</span><span class="ib-file-n">' +
				ctx.esc(att.name) +
				'</span>';
		}
		return (
			'<span class="ib-file' +
			(att.err ? ' is-err' : '') +
			'" title="' +
			ctx.esc(att.err ? att.name + ': ' + att.err : att.name) +
			'">' +
			preview +
			(att.busy
				? '<span class="ag-file-busy">' + ctx.ic('loader', { cls: 'ic-spin' }) + '</span>'
				: '') +
			'<button type="button" class="ib-file-x" data-i="' +
			index +
			'" aria-label="' +
			removeLabel +
			'" title="' +
			removeLabel +
			'">' +
			ctx.ic('x') +
			'</button></span>'
		);
	}

	function paintAtts(id) {
		var pane = paneOf(id);
		var discussion = stateOf(id);
		var strip = pane && pane.querySelector('.ag-files');
		if (!strip) return;
		strip.hidden = !discussion.atts.length;
		strip.innerHTML = discussion.atts.map(attachmentChipHtml).join('');
		paintSend(id);
	}

	function releasePreview(url) {
		if (!url || !window.URL || !URL.revokeObjectURL) return;
		try {
			URL.revokeObjectURL(url);
		} catch (err) {
			// not critical, carry on
		}
	}

	function addFiles(c, list) {
		var discussion = stateOf(c.id);
		var tooBig = [];
		var overLimit = false;
		Array.prototype.forEach.call(list || [], function (file) {
			if (!file) return;
			if (discussion.atts.length >= FILE_COUNT_LIMIT) {
				overLimit = true;
				return;
			}
			if (file.size > FILE_SIZE_LIMIT) {
				tooBig.push(file.name);
				return;
			}
			var att = {
				name: file.name || 'file',
				size: file.size,
				kind: /^image\//.test(file.type || '') ? 'image' : 'file',
				url: '',
				path: '',
				busy: true,
				err: '',
				file: file,
			};
			if (att.kind === 'image' && window.URL && URL.createObjectURL) {
				try {
					att.url = URL.createObjectURL(file);
				} catch (err) {
					att.url = '';
				}
			}
			discussion.atts.push(att);
			upload(c, att);
		});
		if (tooBig.length)
			ctx.toast(tr('ht.file_big', { ten: tooBig.join(', '), mb: FILE_SIZE_LIMIT / 1048576 }));
		if (overLimit) ctx.toast(tr('ib.ag_att_max', { n: FILE_COUNT_LIMIT }));
		paintAtts(c.id);
	}

	// Sends one file to /upload, the staging area every chat box uses; the chip spins until it is kept.
	async function upload(c, att) {
		var form = new FormData();
		form.append('file', att.file, att.name);
		try {
			var res = await fetch('/upload', { method: 'POST', body: form, credentials: 'same-origin' });
			var reply = {};
			try {
				reply = await res.json();
			} catch (err) {
				reply = {};
			}
			if (!res.ok || !reply.ok || !reply.staged) {
				throw new Error(
					(reply && (reply.error || reply.detail)) || tr('cb.loi_ma', { ma: res.status }),
				);
			}
			att.path = reply.staged;
			att.file = null;
			// The server's copy keeps the picture visible after sending and after a reload.
			if (reply.url) {
				releasePreview(att.url);
				att.url = att.kind === 'image' ? reply.url : '';
				att.raw = reply.url;
			}
		} catch (err) {
			att.err = err.message || String(err);
		}
		att.busy = false;
		paintAtts(c.id);
	}

	function dropAtt(c, index) {
		var discussion = stateOf(c.id);
		var removed = discussion.atts.splice(index, 1)[0];
		if (removed && removed.url && /^blob:/.test(removed.url)) releasePreview(removed.url);
		paintAtts(c.id);
	}

	// Once a second during a turn only the stage and the seconds change; face and dots keep animating.
	function paintWork(id) {
		var pane = paneOf(id);
		var discussion = stateOf(id);
		var working = pane && pane.querySelector('.ag-work');
		if (!working || !discussion.busy) return;
		var stageText = working.querySelector('.ag-stage');
		var seconds = working.querySelector('.ag-working small');
		if (!stageText || !seconds) {
			working.outerHTML = workHtml(discussion);
			return;
		}
		stageText.textContent = workStage(discussion);
		seconds.textContent = workSecs(discussion);
	}

	// ---------------------------------------------------------------- server calls
	function markBusy(discussion, stage) {
		discussion.busy = true;
		discussion.stage = stage;
		discussion.start = Date.now();
	}

	async function load(c) {
		var discussion = stateOf(c.id);
		discussion.loading = true;
		try {
			var answer = await ctx.api('/conversations/' + c.id + '/agent-chat');
			takeAgent(discussion, answer);
			discussion.mode = answer.mode || null;
			if (!discussion.busy) discussion.messages = answer.messages || [];
			if (answer.busy && !discussion.busy) {
				markBusy(discussion, 'think');
				startTick();
				pollWhileBusy(c);
			}
		} catch (err) {
			discussion.err = err.message;
		}
		discussion.loaded = true;
		discussion.loading = false;
		paintHead(c);
		paintMsgs(c.id);
		paintModes(c.id);
		// Provider names for the model chip: one request serves every discussion for a minute.
		providers().then(function () {
			paintModes(c.id);
		});
	}

	// A turn begun before this page loaded (or in another tab): ask again until it finishes.
	function pollWhileBusy(c) {
		setTimeout(async function () {
			var discussion = stateOf(c.id);
			try {
				var answer = await ctx.api('/conversations/' + c.id + '/agent-chat');
				if (!answer.busy) {
					if (discussion.stopping) discussion.stopped = true;
					discussion.busy = false;
					discussion.stopping = false;
					discussion.messages = answer.messages || discussion.messages;
					discussion.sid = answer.session_id || discussion.sid;
					stopTick();
					paintMsgs(c.id);
					return;
				}
			} catch (err) {
				// asked again below
			}
			pollWhileBusy(c);
		}, 4000);
	}

	function clearComposer(c, discussion) {
		discussion.typed = '';
		discussion.atts = [];
		var box = composerOf(c.id);
		if (box) {
			box.value = '';
			growTyping(box);
		}
	}

	// Returns false (after telling the owner) when waiting files block sending.
	function attachmentsReady(discussion) {
		if (
			discussion.atts.some(function (att) {
				return att.busy;
			})
		) {
			ctx.toast(tr('ib.ag_att_wait'));
			return false;
		}
		// A file that failed to upload is never dropped quietly; it must be removed first (main chat rule).
		if (
			discussion.atts.some(function (att) {
				return att.err;
			})
		) {
			ctx.toast(tr('ib.ag_att_failed'));
			return false;
		}
		return true;
	}

	function uploadedAtts(discussion) {
		return discussion.atts.filter(function (att) {
			return att.path;
		});
	}

	function sentFiles(atts) {
		return atts.map(function (att) {
			return { name: att.name, kind: att.kind, url: att.raw || '' };
		});
	}

	// Ends a turn according to the final stream body.
	function settleTurn(c, discussion, result) {
		var body = result.body || {};
		steerState(discussion, body.dropped, 'dropped');
		// Messages the finished turn was working for: answered, stopped, or (an error, shown below the
		// list) nothing more to say about them.
		discussion.messages.forEach(function (message) {
			if (!message.steer || message.steer.state !== 'turn') return;
			if (body.ok) message.steer.state = 'read';
			else message.steer.state = body.code === 'stopped' ? 'dropped' : '';
		});
		var keepSession = function () {
			if (body.session_id && !discussion.sid) {
				discussion.sid = body.session_id;
				paintHead(c);
			}
		};
		if (result.status === 200 && body.ok && body.message) {
			placeAnswer(discussion, body.message);
			keepSession();
		} else if (body.code === 'stopped') {
			discussion.stopped = true;
			keepSession();
		} else {
			discussion.err =
				body.error || tr(result.lost ? 'ib.aiw_lost' : 'cb.loi_ma', { ma: result.status });
			callAnswer(c.id, null, discussion.err);
		}
		return body;
	}

	// `follow`: messages already shown, typed while the last answer ran but read by no turn (it had
	// just ended); they travel as this message, with no new bubble. `spoken`: words heard during a
	// call, which leave the typed text and the waiting files alone.
	async function send(c, text, follow, spoken) {
		var discussion = stateOf(c.id);
		var words = String(text || '').trim();
		if (discussion.reason) return;
		if (discussion.busy) {
			if (!follow) steer(c, text, spoken);
			return;
		}
		var atts = [];
		if (!follow && !spoken) {
			if (!attachmentsReady(discussion)) return;
			atts = uploadedAtts(discussion);
		}
		if (!words && !atts.length) return;
		discussion.err = '';
		discussion.stopped = false;
		discussion.stopping = false;
		if (follow) {
			follow.forEach(function (message) {
				message.steer.state = 'turn';
			});
		} else {
			discussion.messages.push({
				role: 'user',
				text: words,
				ts: nowSeconds(),
				files: sentFiles(atts),
			});
			if (!spoken) clearComposer(c, discussion);
		}
		markBusy(discussion, 'read');
		paintCall();
		paintAtts(c.id);
		startTick();
		paintMsgs(c.id);
		var result = { status: 0, body: {} };
		try {
			var paths = atts.length
				? JSON.stringify(
						atts.map(function (att) {
							return att.path;
						}),
					)
				: null;
			var res = await fetch('/conversations/' + c.id + '/agent-chat', {
				method: 'POST',
				body: ctx.fd({ text: words, stream: '1', files: paths }),
			});
			result = await ctx.readStream(res, function (ev) {
				onStreamEvent(c, discussion, ev);
			});
		} catch (err) {
			result = { status: 0, body: { error: err.message } };
		}
		discussion.busy = false;
		stopTick();
		var body = settleTurn(c, discussion, result);
		discussion.stopping = false;
		paintCall();
		// Whatever was sent just as the answer ended reached no turn: it goes now, unless the owner stopped.
		var leftover = discussion.later.splice(0);
		var stopped = body.code === 'stopped';
		if (leftover.length && stopped) {
			leftover.forEach(function (message) {
				message.steer.state = 'dropped';
			});
		}
		paintMsgs(c.id);
		if (leftover.length && !stopped) {
			var joined = leftover
				.map(function (message) {
					return message.steer.body;
				})
				.join('\n\n');
			send(c, joined, leftover);
		}
	}

	function onStreamEvent(c, discussion, ev) {
		if (ev.type === 'stage' && ev.stage) {
			discussion.stage = String(ev.stage);
			paintWork(c.id);
			return;
		}
		if (ev.type === 'steer_read' || ev.type === 'steer_turn') {
			var startsTurn = ev.type === 'steer_turn';
			steerState(discussion, ev.ids, startsTurn ? 'turn' : 'read');
			if (startsTurn) {
				discussion.stage = 'read';
				discussion.start = Date.now();
			}
			paintMsgs(c.id);
			return;
		}
		// An answer before the final one: the server carries on with what was sent meanwhile.
		if (ev.type === 'answer' && ev.body && ev.body.message) {
			placeAnswer(discussion, ev.body.message);
			paintMsgs(c.id);
		}
	}

	// A message typed while the agent answers: shown at once with its status, then given to the turn.
	async function steer(c, text, spoken) {
		var discussion = stateOf(c.id);
		if (discussion.stopping) return;
		if (!spoken && !attachmentsReady(discussion)) return;
		var atts = spoken ? [] : uploadedAtts(discussion);
		var words = String(text || '').trim();
		if (!words && !atts.length) return;
		// Files travel as their paths, the way the main chat adds to running work.
		var fileLines = atts
			.map(function (att) {
				return '\uD83D\uDCCE ' + att.path;
			})
			.join('\n');
		var payload = atts.length ? words + (words ? '\n\n' : '') + fileLines : words;
		var message = {
			role: 'user',
			text: words,
			ts: nowSeconds(),
			steer: { state: 'sent', body: payload },
			files: sentFiles(atts),
		};
		discussion.messages.push(message);
		if (!spoken) {
			clearComposer(c, discussion);
			paintAtts(c.id);
		}
		paintMsgs(c.id);
		var reply = {};
		var status = 0;
		try {
			var res = await fetch('/conversations/' + c.id + '/agent-chat/steer', {
				method: 'POST',
				body: ctx.fd({ text: payload }),
			});
			status = res.status;
			try {
				reply = await res.json();
			} catch (err) {
				reply = {};
			}
		} catch (err) {
			reply = { error: err.message };
		}
		if (reply.ok) {
			message.steer.id = reply.id;
			if (message.steer.state === 'sent')
				message.steer.state = reply.mode === 'live' ? 'live' : 'after';
		} else if (reply.code === 'idle' && discussion.busy) {
			// The answer was finishing: this becomes the next message once it is in.
			message.steer.state = 'after';
			discussion.later.push(message);
		} else if (reply.code === 'idle') {
			message.steer.state = 'turn';
			send(c, payload, [message]);
			return;
		} else {
			message.steer.state = 'failed';
			message.steer.err = reply.error || tr('cb.loi_ma', { ma: status });
		}
		paintMsgs(c.id);
	}

	function steerState(discussion, ids, state) {
		if (!ids || !ids.length) return;
		discussion.messages.forEach(function (message) {
			var steerInfo = message.steer;
			if (steerInfo && steerInfo.id != null && ids.indexOf(steerInfo.id) >= 0)
				steerInfo.state = state;
		});
	}

	var UNREAD_STEER = ['sent', 'live', 'after'];

	// An answer lands after what its turn read and before the owner's messages it has not read yet
	// (those wait for the next turn), so the order matches what happened and what a reload shows.
	function placeAnswer(discussion, answer) {
		callAnswer(discussion.id, answer);
		var messages = discussion.messages;
		var insertAt = messages.length;
		while (insertAt > 0) {
			var previous = messages[insertAt - 1];
			if (!previous.steer || UNREAD_STEER.indexOf(previous.steer.state) < 0) break;
			insertAt -= 1;
		}
		messages.splice(insertAt, 0, answer);
	}

	// Stop asks the server to cancel the turn and kill its engine; send()'s stream then ends with
	// "stopped". A turn begun in another tab (pollWhileBusy) stops the same way and its poll notices.
	async function stop(c) {
		var discussion = stateOf(c.id);
		if (!discussion.busy || discussion.stopping) return;
		discussion.stopping = true;
		paintSend(c.id);
		var answer = null;
		try {
			answer = await ctx.api('/conversations/' + c.id + '/agent-chat/stop', { method: 'POST' });
		} catch (err) {
			discussion.stopping = false;
			paintSend(c.id);
			ctx.toast(tr('ib.ag_err', { err: err.message }));
			return;
		}
		// Nothing was running any more (the answer was on its way): the stream delivers it.
		if (answer && !answer.stopped) {
			discussion.stopping = false;
			paintSend(c.id);
		}
	}

	function partAt(discussion, messageIndex, partIndex) {
		return ((discussion.messages[messageIndex] || {}).parts || [])[partIndex];
	}

	// Apply `update` to every part of type `type` whose key is `key`, in every message.
	function eachPartWithKey(discussion, type, key, update) {
		discussion.messages.forEach(function (message) {
			(message.parts || []).forEach(function (part) {
				if (part.type === type && part.key === key) update(part);
			});
		});
	}

	// Send on a reply card: the card's words go to the customer through the inbox's own sending, and
	// every card of that proposal switches to its sent look. A refusal (already sent elsewhere)
	// reloads the discussion to show what really happened.
	async function sendCard(c, messageIndex, partIndex, text) {
		var discussion = stateOf(c.id);
		var part = partAt(discussion, messageIndex, partIndex);
		var words = String(text || '').trim();
		if (!part || !part.key || !words || discussion.sending) return;
		discussion.sending = part.key;
		paintMsgs(c.id);
		var answer;
		try {
			answer = await ctx.api('/conversations/' + c.id + '/agent-chat/send', {
				method: 'POST',
				body: ctx.fd({ text: words, key: part.key }),
			});
		} catch (err) {
			discussion.sending = '';
			paintMsgs(c.id);
			ctx.toast(tr('ib.ag_err', { err: err.message }));
			load(c);
			return;
		}
		discussion.sending = '';
		eachPartWithKey(discussion, 'reply', answer.key, function (card) {
			card.state = 'sent';
			card.sent_text = answer.sent_text;
			card.sent_at = answer.sent_at;
		});
		delete discussion.edits[answer.key];
		paintMsgs(c.id);
		var isPublic = !!(ctx.isPublic && ctx.isPublic(ctx.conv(c.id) || c));
		if (!isPublic && answer.bot_on_duty) {
			// The bot stays on this chat; one tap pauses it when the owner wants to take over by hand.
			ctx.toast(
				tr('ib.ag_sent_on_duty'),
				function () {
					pauseBot(c);
				},
				tr('ib.ag_pause_bot'),
			);
		} else {
			var sentKey = isPublic ? 'ib.ag_sent_pub' : answer.tiep_quan ? 'ib.ag_sent_took' : 'ib.ag_sent';
			ctx.toast(tr(sentKey));
		}
		if (ctx.onSent) ctx.onSent(c);
	}

	async function pauseBot(c) {
		try {
			await ctx.api('/conversations/' + c.id + '/mode', { method: 'POST', body: ctx.fd({ mode: 'human' }) });
		} catch (err) {
			ctx.toast(tr('ib.ag_err', { err: err.message }));
			return;
		}
		ctx.toast(tr('ib.ag_bot_paused'));
		if (ctx.onSent) ctx.onSent(c);
	}

	async function ruleAct(c, messageIndex, partIndex, action, where) {
		var discussion = stateOf(c.id);
		var message = discussion.messages[messageIndex];
		var part = message && message.parts && message.parts[partIndex];
		if (!part) return;
		var answer;
		try {
			answer = await ctx.api('/conversations/' + c.id + '/agent-chat/rule', {
				method: 'POST',
				body: ctx.fd({ text: part.text, action: action, where: where || 'all' }),
			});
		} catch (err) {
			ctx.toast(tr('ib.ag_err', { err: err.message }));
			return;
		}
		// The same rule can appear in several answers; all of its cards follow.
		eachPartWithKey(discussion, 'rule', answer.key, function (card) {
			card.state = answer.state;
			card.where = answer.where;
		});
		paintMsgs(c.id);
		if (action === 'save') {
			var savedKey = answer.where === 'one' ? 'ib.ag_saved_one' : 'ib.ag_saved_all';
			ctx.toast(tr(savedKey, { name: agentName(discussion) }));
		}
		if (where === 'one' || action === 'undo') ctx.onProfile(c);
	}

	function openPartners(slug, sessionId) {
		var openWorkspace = function () {
			var workspace = window.NaotaWorkspace;
			if (!workspace || !workspace.openCommand) return false;
			workspace.openCommand('agent', slug, sessionId);
			return true;
		};
		if (openWorkspace()) return;
		if (window.NaotaNapCham) window.NaotaNapCham.goi('congviec', openWorkspace);
	}

	async function copy(text) {
		try {
			await navigator.clipboard.writeText(text);
			ctx.toast(tr('ib.ag_copied'));
		} catch (err) {
			if (ctx.copyText && (await ctx.copyText(text))) ctx.toast(tr('ib.ag_copied'));
		}
	}

	// ---------------------------------------------------------------- composer
	var BOX_MAX_HEIGHT = 200;

	function grow(area) {
		area.style.height = 'auto';
		area.style.height = Math.min(area.scrollHeight, BOX_MAX_HEIGHT) + 'px';
	}

	// Typing used to lag. Where the browser supports it the box grows in CSS (`field-sizing`,
	// inbox-v5.css) and nothing is measured per key. Elsewhere the height is read once per frame and
	// the box is collapsed to re-measure only when the text got shorter: collapsing on every key made
	// each keystroke lay the page out twice.
	var FIELD_SIZING = !!(window.CSS && CSS.supports && CSS.supports('field-sizing', 'content'));

	function growTyping(area) {
		if (FIELD_SIZING || area._growing) return;
		var schedule = window.requestAnimationFrame || setTimeout;
		area._growing = schedule(function () {
			area._growing = 0;
			var length = area.value.length;
			var shrank = length < (area._grownLen || 0);
			area._grownLen = length;
			if (shrank) {
				grow(area);
				return;
			}
			if (area.scrollHeight > area.clientHeight && area.clientHeight < BOX_MAX_HEIGHT) {
				area.style.height = Math.min(area.scrollHeight, BOX_MAX_HEIGHT) + 'px';
			}
		});
	}

	function wireComposer(box, c, area) {
		var discussion = stateOf(c.id);
		var acts = window.NaotaActs;
		var composing = acts
			? acts.trackComposition(area)
			: function () {
					return false;
				};
		area.onkeydown = function (ev) {
			var sends = acts
				? acts.enterSends(ev, composing())
				: ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing;
			if (!sends) return;
			ev.preventDefault();
			send(c, area.value);
		};
		area.oninput = function () {
			discussion.typed = area.value;
			growTyping(area);
			if (discussion.busy) paintSend(c.id);
		};
		// On a phone with the keyboard up the panel keeps only the agent's name, the messages and this
		// box (inbox-v5.css `.is-typing`). The class leaves a moment after focus does, so the rows that
		// come back never shift Send out from under a tapping finger.
		area.addEventListener('focus', function () {
			clearTimeout(box._typingOff);
			box.classList.add('is-typing');
		});
		area.addEventListener('blur', function () {
			clearTimeout(box._typingOff);
			box._typingOff = setTimeout(function () {
				box.classList.remove('is-typing');
			}, 300);
		});
		// A pasted picture joins the files, as in the main chat; pasted text stays text.
		area.onpaste = function (ev) {
			var pasted = (ev.clipboardData && ev.clipboardData.files) || [];
			if (!pasted.length) return;
			ev.preventDefault();
			addFiles(c, pasted);
		};
		box.querySelector('.ag-send').onclick = function () {
			if (stateOf(c.id).busy && !hasDraft(c.id)) stop(c);
			else send(c, area.value);
		};
		var plusButton = box.querySelector('.ag-plus');
		var picker = box.querySelector('.ag-plus-in');
		plusButton.onclick = function () {
			picker.value = '';
			picker.click();
		};
		picker.onchange = function () {
			addFiles(c, Array.prototype.slice.call(picker.files || []));
			picker.value = '';
		};
		box.querySelector('.ag-files').onclick = function (ev) {
			var remove = ev.target && ev.target.closest && ev.target.closest('.ib-file-x');
			if (remove) dropAtt(c, Number(remove.getAttribute('data-i')) || 0);
		};
	}

	function wireChips(box, c, area) {
		var discussion = stateOf(c.id);
		box.querySelector('.ag-mic').onclick = function () {
			mic(c, area, box.querySelector('.ag-mic'));
		};
		box.querySelector('.ag-mmodel').onclick = function () {
			openModel(c);
		};
		box.querySelector('.ag-meff').onclick = function () {
			openEffort(c);
		};
		box.querySelector('.ag-call').onclick = function () {
			if (activeCall && activeCall.id === c.id) callEnd();
			else callStart(c);
		};
		box.querySelectorAll('.ag-qc').forEach(function (chipButton) {
			chipButton.onclick = function () {
				var chip = QUICK_CHIPS[Number(chipButton.getAttribute('data-q')) || 0];
				if (!chip.prefill) {
					send(c, tr(chip.ask));
					return;
				}
				area.value = tr(chip.prefill);
				discussion.typed = area.value;
				growTyping(area);
				area.focus();
				try {
					area.setSelectionRange(area.value.length, area.value.length);
				} catch (err) {
					// not critical, carry on
				}
			};
		});
	}

	function editedPart(c, card) {
		var messageIndex = Number(card.getAttribute('data-mi'));
		var partIndex = Number(card.getAttribute('data-pi'));
		return partAt(stateOf(c.id), messageIndex, partIndex);
	}

	function wireMessages(box, c) {
		var list = box.querySelector('.ag-msgs');
		// The list sticks to the newest message when it gets shorter (keyboard coming up, the box
		// growing a line) if it was read to the end. A list scrolled up stays put, and so does a reply
		// card being edited (the focusin handler scrolls that card into view itself).
		list._atEnd = true;
		list.addEventListener(
			'scroll',
			function () {
				list._atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
			},
			{ passive: true },
		);
		if (window.ResizeObserver) {
			new ResizeObserver(function () {
				var active = document.activeElement;
				if (!list._atEnd || (isCardEditor(active) && list.contains(active))) return;
				list.scrollTop = list.scrollHeight;
			}).observe(list);
		}
		// With the phone keyboard up, bring the edited draft's buttons (Send, Copy) into view.
		list.addEventListener('focusin', function (ev) {
			var editor = ev.target;
			if (!isCardEditor(editor)) return;
			setTimeout(function () {
				var card = editor.closest && editor.closest('.ag-card');
				var actions = card && card.querySelector('.ag-sendc, .ag-copy');
				try {
					(actions || editor).scrollIntoView({ block: 'nearest' });
				} catch (err) {
					// not critical, carry on
				}
			}, 350);
		});
		// What the owner types into a reply card is kept per card, so no redraw can lose it.
		list.oninput = function (ev) {
			var editor = ev.target;
			if (!isCardEditor(editor)) return;
			var card = editor.closest('.ag-card');
			var part = card && editedPart(c, card);
			if (part && part.key) stateOf(c.id).edits[part.key] = editor.value;
			grow(editor);
		};
		list.onclick = function (ev) {
			var button = ev.target && ev.target.closest && ev.target.closest('button');
			var card = button && button.closest('.ag-card');
			if (!card) return;
			var messageIndex = Number(card.getAttribute('data-mi'));
			var partIndex = Number(card.getAttribute('data-pi'));
			var part = partAt(stateOf(c.id), messageIndex, partIndex);
			if (!part) return;
			var editor = card.querySelector('.ag-edit');
			var wording = editor ? editor.value : part.text;
			var has = function (name) {
				return button.classList.contains(name);
			};
			if (has('ag-sendc')) {
				sendCard(c, messageIndex, partIndex, wording);
			} else if (has('ag-copy')) {
				copy(wording);
			} else if (has('ag-save')) {
				var chosen = card.querySelector('input[type=radio]:checked');
				ruleAct(c, messageIndex, partIndex, 'save', chosen ? chosen.value : 'all');
			} else if (has('ag-drop')) {
				ruleAct(c, messageIndex, partIndex, 'drop');
			} else if (has('ag-undo')) {
				ruleAct(c, messageIndex, partIndex, 'undo');
			}
		};
	}

	function wire(box, c) {
		var area = box.querySelector('.ib-cin textarea');
		area.value = stateOf(c.id).typed || '';
		if (area.value && !FIELD_SIZING) grow(area);
		wireComposer(box, c, area);
		wireChips(box, c, area);
		wireMessages(box, c);
	}

	// ---------------------------------------------------------------- calling the agent
	// Hands-free like the main chat's basic call: the panel listens (voice.js, with the owner's
	// language, voice and speech-to-text settings from the main chat), a finished sentence is sent
	// as a message, the answer is read aloud, then it listens again. While the agent works it keeps
	// listening, and what is said then joins the running work. Only one call at a time, never next to
	// the main chat's call: starting either ends the other. Leaving the chat or the panel hangs up.
	var activeCall = null; // {id, v, state: 'listening' | 'thinking' | 'speaking', muted, start, heard, timer, gone}

	function callConv(id) {
		return (ctx && ctx.conv && ctx.conv(id)) || { id: id };
	}

	// The main chat's call is shown on its mic button (composer-dictate.js checks it the same way).
	// app.js is not touched: it loads at start-up and may only get smaller
	// (test_startup_bundle_single_page.js).
	function mainCallBtn() {
		var button = document.getElementById('voiceBtn');
		if (!button) return null;
		var inCall = button.classList.contains('handsfree') || button.classList.contains('in-call');
		return inCall ? button : null;
	}

	function settledCallState(call) {
		return stateOf(call.id).busy ? 'thinking' : 'listening';
	}

	function callVoiceSettings() {
		try {
			return (window.NaotaVoiceMode && window.NaotaVoiceMode.voice) || {};
		} catch (err) {
			return {};
		}
	}

	function callStart(c) {
		var discussion = stateOf(c.id);
		if (discussion.reason) return;
		if (activeCall) callEnd();
		closeModes();
		if (typeof window.NaotaVoice !== 'function' && typeof NaotaVoice !== 'function') {
			ctx.toast(tr('ib.ag_call_unsupported'));
			return;
		}
		var VoiceEngine = window.NaotaVoice || NaotaVoice;
		// One mic at a time: a call in the main chat is hung up first, as tapping its mic would. This
		// call uses the owner's voice settings, read from the main chat (app.js NaotaVoiceMode.voice).
		var mainCall = mainCallBtn();
		if (mainCall) {
			try {
				mainCall.click();
			} catch (err) {
				// not critical, carry on
			}
		}
		var settings = callVoiceSettings();
		if (dictation) {
			try {
				dictation.cancel();
			} catch (err) {
				// not critical, carry on
			}
		}
		var call = { id: c.id, state: 'listening', muted: false, start: Date.now(), heard: '' };
		var voice = new VoiceEngine({
			lang: settings.lang || 'vi-VN',
			onInterim: function (text) {
				if (activeCall !== call) return;
				call.heard = String(text || '');
				paintHeard();
			},
			onTranscript: function (text) {
				if (activeCall !== call) return;
				var words = String(text || '').trim();
				call.heard = '';
				paintHeard();
				if (!words) return;
				if (!stateOf(call.id).busy) call.state = 'thinking';
				paintCall();
				send(callConv(call.id), words, null, true);
			},
			onEnd: function () {
				if (activeCall === call) listenSoon(call);
			},
			onError: function () {
				if (activeCall !== call) return;
				if (voice.micHong && voice.micHong()) {
					ctx.toast(tr('ib.ag_call_mic'));
					callEnd();
					return;
				}
				listenSoon(call, 600);
			},
			onSpeakStart: function () {
				if (activeCall !== call) return;
				call.state = 'speaking';
				paintCall();
			},
			onSpeakEnd: function () {
				if (activeCall !== call) return;
				call.state = settledCallState(call);
				paintCall();
				listenSoon(call, 250);
			},
		});
		if (!voice.isSupported() || !voice.recognition) {
			ctx.toast(tr('ib.ag_call_unsupported'));
			return;
		}
		try {
			if (settings.ttsVoice) voice.setVoice(settings.ttsVoice);
			if (settings.ttsRate) voice.setRate(settings.ttsRate);
			voice.setRecognitionLang(settings.langAuto ? 'auto' : settings.lang || 'vi-VN');
			// Speech is transcribed by the agent's own model, as in that partner's chat (voice.js sttSession).
			voice.sttUpload = !!settings.sttUpload;
			voice.sttSession = function () {
				return stateOf(call.id).sid || '';
			};
		} catch (err) {
			// keep the defaults
		}
		voice.ttsEnabled = true;
		call.v = voice;
		activeCall = call;
		// Keep the screen on: a phone that locks cuts the mic (the main chat's call does the same).
		try {
			if (window.NaotaScreenAwake) window.NaotaScreenAwake.hold();
		} catch (err) {
			// not critical, carry on
		}
		call.timer = setInterval(function () {
			if (activeCall !== call) return;
			// The panel or chat was left. Two ticks in a row are required, so a redraw never hangs up.
			call.gone = paneOf(call.id) ? 0 : (call.gone || 0) + 1;
			if (call.gone >= 2) {
				callEnd();
				return;
			}
			paintClock();
		}, 1000);
		paintCall();
		voice.startListening(false); // still inside the tap: iPhones only allow mic and speaker to start here
	}

	// Listen again unless something holds the turn: the agent speaking, a muted mic, a run still open.
	function listenSoon(call, delay) {
		setTimeout(function () {
			if (activeCall !== call || call.muted || call.state === 'speaking') return;
			var voice = call.v;
			if (voice.isSpeaking && voice.isSpeaking()) return;
			if (!voice.isListening) voice.startListening(true, true);
		}, delay || 300);
	}

	function callEnd() {
		var call = activeCall;
		if (!call) return;
		activeCall = null;
		clearInterval(call.timer);
		try {
			call.v.handsFree = false;
			call.v.cancelListening();
			call.v.stopSpeaking();
		} catch (err) {
			// not critical, carry on
		}
		try {
			if (window.NaotaScreenAwake) window.NaotaScreenAwake.release();
		} catch (err) {
			// not critical, carry on
		}
		paintCall(call.id);
	}

	// "Interrupt": the agent stops reading and the panel listens straight away.
	function callCut() {
		var call = activeCall;
		if (!call) return;
		try {
			call.v.stopSpeaking();
		} catch (err) {
			// not critical, carry on
		}
		call.state = settledCallState(call);
		paintCall();
		listenSoon(call, 50);
	}

	function callMute(want) {
		var call = activeCall;
		if (!call) return;
		call.muted = !!want;
		call.v.muted = call.muted;
		if (call.muted) {
			try {
				call.v.cancelListening();
			} catch (err) {
				// not critical, carry on
			}
			call.heard = '';
		} else {
			listenSoon(call, 50);
		}
		paintCall();
	}

	// During a call the answer is read aloud: its words, then each proposed customer message and each
	// rule, introduced as such. `err` means the turn failed, which is said too so nobody waits in silence.
	function callAnswer(id, answer, err) {
		var call = activeCall;
		if (!call || call.id !== id) return;
		var speech = err ? tr('ib.ag_call_err', { err: err }) : spokenOf(answer);
		if (!speech) {
			call.state = settledCallState(call);
			paintCall();
			return;
		}
		try {
			call.v.cancelListening();
		} catch (cancelErr) {
			// not critical, carry on
		}
		call.heard = '';
		call.state = 'speaking';
		paintCall();
		call.v.enqueueSpeak(speech, { force: true });
	}

	function spokenOf(msg) {
		if (!msg) return '';
		var parts = msg.parts && msg.parts.length ? msg.parts : [{ type: 'text', text: msg.text }];
		var lines = [];
		parts.forEach(function (part) {
			var words = String(part.text || '').trim();
			if (!words) return;
			if (part.type === 'reply') lines.push(tr('ib.ag_call_reply') + ' ' + words);
			else if (part.type === 'rule') lines.push(tr('ib.ag_call_rule') + ' ' + words);
			else lines.push(words);
		});
		return lines.join('\n\n');
	}

	function twoDigits(value) {
		return (value < 10 ? '0' : '') + value;
	}

	function callClock(call) {
		var elapsed = Math.max(0, Math.floor((Date.now() - call.start) / 1000));
		return twoDigits(Math.floor(elapsed / 60)) + ':' + twoDigits(elapsed % 60);
	}

	function callPaneElement(selector) {
		var call = activeCall;
		var pane = call && paneOf(call.id);
		return pane ? pane.querySelector(selector) : null;
	}

	function paintClock() {
		var clock = callPaneElement('.ag-callbar .call-clock');
		if (clock) clock.textContent = callClock(activeCall);
	}

	function paintHeard() {
		var heardLine = callPaneElement('.ag-call-heard');
		if (!heardLine) return;
		heardLine.hidden = !activeCall.heard;
		heardLine.textContent = activeCall.heard;
	}

	function callDisplayState(call) {
		if (call.muted) return 'muted';
		if (call.state === 'speaking') return 'speaking';
		if (stateOf(call.id).busy || call.state === 'thinking') return 'working';
		return 'listening';
	}

	var CALL_STATE_TEXT = {
		muted: 'call.muted',
		speaking: 'ib.ag_call_speaking',
		working: 'ib.ag_call_thinking',
		listening: 'call.listening',
	};

	function callButton(classes, label, extra) {
		return (
			'<button type="button" class="call-btn ' +
			classes +
			'"' +
			(extra || '') +
			'>' +
			ctx.esc(label) +
			'</button>'
		);
	}

	// Draws the call bar of every pane; only the pane in the call shows it. (`id`, a pane whose call
	// just ended, is accepted for callers that want it cleared; every pane is refreshed anyway.)
	function paintCall(id) {
		var call = activeCall;
		var host = panelHost();
		if (!host) return;
		host.querySelectorAll('.ag-pane').forEach(function (pane) {
			var inCall = !!call && String(call.id) === pane.getAttribute('data-conv');
			var bar = pane.querySelector('.ag-callbar');
			var chip = pane.querySelector('.ag-call');
			var heardLine = pane.querySelector('.ag-call-heard');
			// During a call the bar above the box has Hang up, so the chip steps aside.
			if (chip) chip.hidden = inCall;
			if (heardLine && !inCall) {
				heardLine.hidden = true;
				heardLine.textContent = '';
			}
			if (!bar) return;
			bar.hidden = !inCall;
			if (!inCall) {
				bar.innerHTML = '';
				return;
			}
			var shown = callDisplayState(call);
			bar.dataset.state = shown;
			bar.setAttribute('role', 'status');
			bar.innerHTML =
				'<span class="call-dot"></span><span class="call-state">' +
				ctx.esc(tr(CALL_STATE_TEXT[shown])) +
				'</span><span class="call-clock">' +
				callClock(call) +
				'</span>' +
				(shown === 'speaking' ? callButton('call-cut', tr('ib.ag_call_cut')) : '') +
				callButton(
					'call-mute',
					tr(call.muted ? 'call.unmute' : 'call.mute'),
					' aria-pressed="' + (call.muted ? 'true' : 'false') + '"',
				) +
				callButton('call-hangup', tr('call.hangup'));
			var cutButton = bar.querySelector('.call-cut');
			if (cutButton) {
				cutButton.onclick = function () {
					callCut();
				};
			}
			bar.querySelector('.call-mute').onclick = function () {
				callMute(!call.muted);
			};
			bar.querySelector('.call-hangup').onclick = function () {
				callEnd();
			};
		});
		if (call) paintHeard();
	}

	// The main chat starts its call from a tap on its mic (or a scripted click, as the incoming-call
	// card does). Ending this call in the capture phase frees the mic before that one opens it.
	document.addEventListener(
		'click',
		function (ev) {
			if (activeCall && ev.target && ev.target.closest && ev.target.closest('#voiceBtn')) callEnd();
		},
		true,
	);

	var dictation = null;

	function dictationError(code) {
		if (code === 'denied') return 'dict.denied';
		if (code === 'unsupported') return 'dict.unsupported';
		return 'dict.failed';
	}

	function mic(c, area, button) {
		if (activeCall) {
			ctx.toast(tr('ib.ag_call_busy_mic'));
			return;
		}
		var dictate = window.NaotaDictate;
		if (!dictate) {
			ctx.toast(tr('dict.unsupported'));
			return;
		}
		if (dictation) {
			try {
				dictation.stop();
			} catch (err) {
				// not critical, carry on
			}
			return;
		}
		var before = area.value;
		var heard = '';
		var liveText = !(dictate.isPhoneUA && dictate.isPhoneUA());
		var session = dictate.create({
			context: function () {
				var pane = paneOf(c.id);
				if (!dictate.recentMessages || !pane) return [];
				return dictate.recentMessages(pane.querySelector('.ag-msgs'), '.ag-bub, .ag-text', 4);
			},
			onText: function (text, final) {
				heard = String(text || '');
				if (liveText && !final) {
					area.value = dictate.joinText(before, heard);
					growTyping(area);
				}
			},
			onState: function (state) {
				var idle = state === 'idle';
				button.classList.toggle('is-rec', !idle);
				button.innerHTML = ctx.ic(idle ? 'mic' : 'square');
				if (!idle) return;
				dictation = null;
				if (heard) {
					area.value = dictate.joinText(before, heard);
					stateOf(c.id).typed = area.value;
					growTyping(area);
				}
				try {
					area.focus();
				} catch (err) {
					// not critical, carry on
				}
			},
			onError: function (code) {
				ctx.toast(tr(dictationError(code)));
			},
		});
		dictation = session;
		session.start();
	}

	function anyBusy() {
		return Object.keys(discussions).some(function (id) {
			return discussions[id].busy;
		});
	}

	function startTick() {
		if (workTicker) return;
		workTicker = setInterval(function () {
			var running = false;
			Object.keys(discussions).forEach(function (id) {
				if (!discussions[id].busy) return;
				running = true;
				paintWork(id);
			});
			if (!running) stopTick();
		}, 1000);
	}

	function stopTick() {
		if (anyBusy() || !workTicker) return;
		clearInterval(workTicker);
		workTicker = null;
	}

	// The customer chat got a new message: only the count in the head changes.
	function refresh(c) {
		if (paneOf(c.id) && stateOf(c.id).loaded) paintHead(c);
	}

	window.NaotaInboxAgent = {
		mount: mount,
		refresh: refresh,
		has: function (id) {
			return !!paneOf(id);
		},
		// test hooks
		_state: function (id) {
			return stateOf(id);
		},
		_call: function () {
			return activeCall;
		},
		_spokenOf: spokenOf,
	};
})();
