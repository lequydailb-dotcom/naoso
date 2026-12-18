// Teams page: group chats between the owner and assistants. Left: the team list; right: the conversation,
// with a side panel (Jobs / Info / Team) that docks on a wide screen and slides up as a sheet on a phone.
// Sending posts to /teams/{id}/messages with a client_msg_id, so a retry after a network drop reuses the
// same id and the server answers with the stored message instead of starting new work. Replies and state
// changes arrive over the shared socket as the `naota:team-event` window event (app.js translates
// team_message / team_state). Mentions: picking a suggestion inserts "@Name "; at send time only the
// "@Name" still present in the text is called. The *Html builders and the mention/level helpers stay free
// of DOM and network so node tests can run them.
(function () {
	'use strict';

	// Translation lookup. In the browser window.t does the work; under node the Vietnamese table is read once and
	// "{name}" placeholders are filled from `vars` (unknown ones are left as written).
	var nodeStrings = null;
	function tr(i18nKey, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(i18nKey, vars);
		try {
			if (!nodeStrings) nodeStrings = require('./i18n/vi.json');
		} catch (loadErr) {
			return i18nKey;
		}
		var template = String(nodeStrings[i18nKey] || i18nKey);
		return template.replace(/\{(\w+)\}/g, function (whole, slot) {
			var filled = vars ? vars[slot] : null;
			return filled == null ? whole : String(filled);
		});
	}

	// HTML escaping in a single pass over the five significant characters.
	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(raw) {
		if (raw == null) return '';
		return String(raw).replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}
	// Info (i) button and its folded text from info-tip.js. Without NaotaInfo (node tests) the text is rendered
	// unfolded.
	function infoButton() {
		var info = typeof window !== 'undefined' && window.NaotaInfo;
		return info ? info.btn(tr('info.more')) : '';
	}
	function infoBlock(htmlText) {
		var info = typeof window !== 'undefined' && window.NaotaInfo;
		return info ? info.body(htmlText) : '<div class="info-body">' + htmlText + '</div>';
	}
	// Lucide icon from the dashboard, or an empty string under node.
	var iconSvg = function (iconId, iconOpts) {
		var drawIcon = typeof window !== 'undefined' ? window.ic : null;
		return drawIcon ? drawIcon(iconId, iconOpts) : '';
	};

	// Role labels: only job steps get one, plain conversation replies do not.
	var ROLE_LABEL_KEYS = {
		plan: 'teams.role.plan',
		work: 'teams.role.work',
		help: 'teams.role.help',
		synthesize: 'teams.role.synthesize',
	};
	var TURN_ROLE_KEYS = {
		leader_reply: 'teams.role.reply',
		member_reply: 'teams.role.reply',
		plan: 'teams.role.plan',
		work: 'teams.role.work',
		help: 'teams.role.help',
		synthesize: 'teams.role.synthesize',
	};
	// i18n keys are spelled out in full so the i18n checker can find every key in use.
	var STATUS_LABEL_KEYS = {
		done: 'teams.status.done',
		late_cancelled: 'teams.status.late_cancelled',
		late: 'teams.status.late',
		old_revision: 'teams.status.old_revision',
		member_left: 'teams.status.member_left',
		leader_changed: 'teams.status.leader_changed',
		lease_lost: 'teams.status.lease_lost',
	};
	var TEAM_STATUS_LABEL_KEYS = {
		active: 'teams.status_active',
		paused: 'teams.status_paused',
		archived: 'teams.status_archived',
	};
	var BLOCK_REASON_KEYS = {
		failed: 'teams.block.failed',
		interrupted: 'teams.block.interrupted',
		no_leader: 'teams.block.no_leader',
		assignee_removed: 'teams.block.assignee_removed',
		no_progress: 'teams.block.no_progress',
		cap_reached: 'teams.block.cap_reached',
		agent_busy_long: 'teams.block.agent_busy_long',
		waiting_user: 'teams.block.waiting_user',
		cancelled: 'teams.block.cancelled',
		rejected: 'teams.block.rejected',
		approval_expired: 'teams.block.approval_expired',
		acceptance_review: 'teams.block.acceptance_review',
		acceptance_failed: 'teams.block.acceptance_failed',
		acceptance_checking: 'teams.block.acceptance_checking',
		server_ceiling: 'teams.block.server_ceiling',
	};
	var CAP_LABEL_KEYS = {
		task_turns: 'teams.cap.task_turns',
		task_steps: 'teams.cap.task_steps',
		daily_turns: 'teams.cap.daily_turns',
		mentions: 'teams.cap.mentions',
		help_depth: 'teams.cap.help_depth',
		busy_wait_s: 'teams.cap.busy_wait_s',
		judge_daily: 'teams.cap.judge_daily',
		volunteer_k: 'teams.cap.volunteer_k',
		judge_off_batch: 'teams.cap.judge_off_batch',
		reply_parallel: 'teams.cap.reply_parallel',
		auto_jobs: 'teams.cap.auto_jobs',
		react_k: 'teams.cap.react_k',
	};
	var TAB_LABEL_KEYS = { info: 'teams.tab_info', jobs: 'teams.tab_jobs', team: 'teams.tab_team' };
	var LATE_STATUSES = [
		'late_cancelled',
		'late',
		'old_revision',
		'member_left',
		'leader_changed',
		'lease_lost',
	];
	// Caps the owner can edit (team_store.OWNER_CAPS). The first four also accept "no limit", stored as null.
	var OWNER_CAP_FIELDS = [
		'task_turns',
		'task_steps',
		'help_depth',
		'mentions',
		'busy_wait_s',
		'judge_daily',
		'volunteer_k',
		'react_k',
		'auto_jobs',
	];
	var OWNER_UNLIMITED = ['task_turns', 'task_steps', 'help_depth', 'judge_daily'];
	// Two-way mode switches. judge_off_batch: 1 = code filter plus batch judging, 0 = code filter only (applies
	// when an assistant's Resonance is off; owner only). reply_parallel: 1 = everyone mentioned answers at
	// once, 0 = one after another in mention order.
	var CAP_MODE_FIELDS = ['judge_off_batch', 'reply_parallel'];
	// Per mode switch, the label keys for value 1 and value 0.
	var MODE_LABEL_KEYS = {
		judge_off_batch: ['teams.limits.mode_batch', 'teams.limits.mode_code'],
		reply_parallel: ['teams.limits.mode_parallel', 'teams.limits.mode_sequential'],
	};
	// The limits table groups rows by who may change them.
	var LIMIT_GROUPS = [
		{ id: 'owner', key: 'teams.limits.owner' },
		{ id: 'leader', key: 'teams.limits.leader' },
		{ id: 'server', key: 'teams.limits.server' },
		{ id: 'provider', key: 'teams.limits.provider' },
	];
	// Pulse tier labels, full keys for the i18n checker.
	var PULSE_TIER_KEYS = [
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
	var LIMIT_LABEL_KEYS = {
		running_jobs: 'teams.limits.running_jobs',
		max_parallel_teams: 'teams.limits.max_parallel_teams',
		agent_one_turn: 'teams.limits.agent_one_turn',
		engine_slots_cli: 'teams.limits.engine_slots_cli',
		engine_slots_api: 'teams.limits.engine_slots_api',
		job_parallel: 'teams.limits.job_parallel',
		tool_slots: 'teams.limits.tool_slots',
		busy_lease: 'teams.limits.busy_lease',
		no_progress: 'teams.limits.no_progress',
		turn_timeout: 'teams.limits.turn_timeout',
		step_timeout: 'teams.limits.step_timeout',
		admin_ops_per_turn: 'teams.limits.admin_ops_per_turn',
		history_window: 'teams.limits.history_window',
		text_only: 'teams.limits.text_only',
		server_call_ceiling: 'teams.limits.server_call_ceiling',
		max_tier: 'teams.limits.max_tier',
		autonomous_reserve: 'teams.limits.autonomous_reserve',
		agent_daily_calls: 'teams.limits.agent_daily_calls',
		provider_quota: 'teams.limits.provider_quota',
		account: 'teams.limits.account',
	};
	// Caps a full-authority leader may move, always inside the owner's ceiling. There is no daily reply cap any
	// more (team_store.FIXED_CAPS).
	var AUTHORITY_CAPS = ['task_turns', 'task_steps', 'help_depth'];
	var AUTHORITY_CAP_KEYS = {
		task_turns: 'teams.cap.task_turns',
		task_steps: 'teams.cap.task_steps',
		help_depth: 'teams.cap.help_depth',
		daily_turns: 'teams.cap.daily_turns',
		judge_daily: 'teams.cap.judge_daily',
		volunteer_k: 'teams.cap.volunteer_k',
	};
	// Judge caps for a full-authority leader. Kept out of AUTHORITY_CAPS so levelOf and grantFor keep their
	// meaning; the detailed grant box shows them as two extra rows.
	var AUTHORITY_JUDGE_CAPS = ['judge_daily', 'volunteer_k'];
	// Providers that may be granted unlimited turns. A team turn runs on the assistant's model or the main one,
	// so the label is the real provider of that turn. An old "aux" grant no longer matches any turn and
	// therefore falls back to the team cap, which is only ever stricter.
	var PROVIDER_LIST = [
		{ id: 'anthropic-cli', key: 'teams.auth.provider_claude' },
		{ id: 'openai-oauth', key: 'teams.auth.provider_codex' },
	];
	var PINNED_KEYS = [
		'teams.auth.fixed_server',
		'teams.auth.fixed_provider',
		'teams.auth.fixed_account',
		'teams.auth.fixed_technical',
	];
	// Leader autonomy levels on top of full authority. Level 2: moderate ceilings, no interrupting. Level 3: no
	// ceiling and may interrupt; model turns still follow the team cap because no provider is unlimited, so the
	// owner's plan quota holds.
	var LEVEL_TWO_CEILINGS = { task_turns: 24, task_steps: 12, help_depth: 3 };
	var LEVEL_LIST = [
		{ n: 1, key: 'teams.level_1', desc: 'teams.level_1_desc' },
		{ n: 2, key: 'teams.level_2', desc: 'teams.level_2_desc' },
		{ n: 3, key: 'teams.level_3', desc: 'teams.level_3_desc' },
	];
	// Emoji reactions, chips and picker live in reactions.js (shared with private chat); this file keeps thin
	// wrappers with the "tm" class prefix.
	var jobReplies =
		(typeof window !== 'undefined' && window.NaotaReactions) || require('./reactions.js');
	var REACTIONS = jobReplies.EMOJI;
	var COMMENT_LIMIT = jobReplies.COMMENT_MAX;
	var INPUT_MAX_HEIGHT = 132; // the composer grows with its text up to about five lines
	var nextReaction = jobReplies.nextReaction;
	// One nonce per action: a retry after a network error resends it, success or a 4xx starts a fresh one.
	var reactionNonces = jobReplies.nonceKeeper(newClientId);

	// Reactions are bare emoji as in common messengers. Correcting an answer is done by replying to it, so this
	// page sends reasons, axis and comment empty even though the route accepts them. The pill and the corner
	// widget come from reactions.js.
	function reactBarHtml(msg, current) {
		return jobReplies.barHtml(msg.id, current, { prefix: 'tm' });
	}

	// The newest assistant message always shows its reaction corner; older ones reveal it on hover.
	function reactCornerHtml(msg, lastItem) {
		return jobReplies.cornerHtml(msg.id, msg.reaction, {
			prefix: 'tm',
			last: lastItem,
			icon: iconSvg('thumbs-up'),
		});
	}

	// Action row under the bubble (time, reply, copy, pin), shown on hover. Touch devices use swipe-to-reply
	// and long press instead.
	function msgActions() {
		if (typeof window !== 'undefined' && window.NaotaActs) return window.NaotaActs;
		try {
			return require('./chat-acts.js');
		} catch (ev) {
			return null;
		}
	}

	function timeMarkup(msg) {
		var acts = msgActions();
		// Team messages store epoch seconds while the shared formatter expects Date input.
		var millis =
			Number(msg.ts) > 0 ? (Number(msg.ts) < 1e12 ? Number(msg.ts) * 1000 : Number(msg.ts)) : 0;
		var tm = acts && millis ? acts.fmtTime(millis) : '';
		return tm
			? '<span class="tm-time" title="' +
					escapeHtml(acts.fmtTimeFull(millis)) +
					'">' +
					escapeHtml(tm) +
					'</span>'
			: '';
	}

	function hoverActsHtml(msg) {
		var ident = escapeHtml(msg.id);
		return (
			'<div class="tm-hacts">' +
			timeMarkup(msg) +
			'<button type="button" class="tm-hact" data-reply="' +
			ident +
			'" aria-label="' +
			escapeHtml(tr('teams.msg_reply')) +
			'" title="' +
			escapeHtml(tr('teams.msg_reply')) +
			'">' +
			iconSvg('quote') +
			'</button>' +
			'<button type="button" class="tm-hact" data-copy="' +
			ident +
			'" aria-label="' +
			escapeHtml(tr('teams.copy')) +
			'" title="' +
			escapeHtml(tr('teams.copy')) +
			'">' +
			iconSvg('copy') +
			'</button>' +
			((msg.meta || {}).decision
				? ''
				: '<button type="button" class="tm-hact" data-decision="' +
					ident +
					'" data-on="1" aria-label="' +
					escapeHtml(tr('teams.decision_pin')) +
					'" title="' +
					escapeHtml(tr('teams.decision_pin')) +
					'">' +
					iconSvg('pin') +
					'</button>') +
			'</div>'
		);
	}

	// Long-press sheet on touch screens: emoji row for assistant messages, then Reply / Copy / Pin.
	function sheetHtml(msg, isMine) {
		var ident = escapeHtml(msg.id);
		var current = msg.reaction && msg.reaction.value !== 'none' ? msg.reaction.value : '';
		var button = function (attrText, iconName, keyName) {
			return (
				'<button type="button" class="tm-sheet-act" ' +
				attrText +
				'>' +
				iconSvg(iconName) +
				'<span>' +
				escapeHtml(tr(keyName)) +
				'</span></button>'
			);
		};
		return (
			'<div class="tm-sheet" data-panel="' +
			ident +
			'" role="dialog" aria-label="' +
			escapeHtml(tr('teams.msg_more')) +
			'">' +
			(isMine ? '' : reactBarHtml(msg, current)) +
			'<div class="tm-sheet-acts">' +
			button('data-reply="' + ident + '"', 'reply', 'teams.msg_reply') +
			button('data-copy="' + ident + '"', 'copy', 'teams.copy') +
			((msg.meta || {}).decision
				? ''
				: button('data-decision="' + ident + '" data-on="1"', 'pin', 'teams.decision_pin')) +
			button('data-react-close="' + ident + '"', 'x', 'teams.close') +
			'</div></div>'
		);
	}

	// Message body: assistant text uses the main chat's markdown renderer so both chats look alike; owner text
	// stays plain, topped by a quote block when it replies to something.
	function quoteModule() {
		if (typeof window !== 'undefined' && window.NaotaQuote) return window.NaotaQuote;
		try {
			return require('./chat-quote.js');
		} catch (ev) {
			return null;
		}
	}

	// Splits a reply quote "Name: words" into {who, words}; who is empty when no name leads.
	var QUOTE_AUTHOR = /^([^:\n]{1,60}):\s+([\s\S]*)$/;
	function splitQuote(qv) {
		var msgItem = QUOTE_AUTHOR.exec(String(qv == null ? '' : qv));
		return msgItem
			? { who: msgItem[1], words: msgItem[2] }
			: { who: '', words: String(qv == null ? '' : qv) };
	}

	function quoteMarkup(qv) {
		var part = splitQuote(qv);
		// The quote is a button that scrolls back to the quoted message, like in the main chat.
		return (
			'<button type="button" class="tm-quote tm-quote-src" data-quote-src="1" title="' +
			escapeHtml(tr('cact.quote_jump')) +
			'">' +
			'<span class="tm-quote-ico" aria-hidden="true">' +
			iconSvg('quote') +
			'</span><span class="tm-quote-body">' +
			(part.who
				? '<b>' + escapeHtml(part.who) + '</b>' + escapeHtml(part.words)
				: escapeHtml(part.words)
			).replace(/\n/g, '<br>') +
			'</span></button>'
		);
	}

	// When an assistant answers another message, that message is shown above it and is clickable.
	function replyRefHtml(msg, context) {
		var toVal = msg.reply_to != null ? Number(msg.reply_to) : 0;
		var tm = toVal && context && context.byId ? context.byId[toVal] : null;
		if (!tm) return '';
		var isMine = tm.author_kind === 'owner';
		var item = isMine
			? null
			: findMember(context.members, tm.author_ref) ||
				(context.authors || {})[tm.author_ref] ||
				null;
		var whoVal = isMine
			? tr('teams.owner')
			: tm.author_kind === 'agent'
				? item
					? item.name || item.slug
					: tm.author_ref
				: tr('teams.system');
		return (
			'<button type="button" class="tm-quote tm-quote-ref" data-jump="' +
			escapeHtml(tm.id) +
			'" data-ts="' +
			escapeHtml(tm.ts) +
			'" title="' +
			escapeHtml(tr('teams.quote_open')) +
			'"><span class="tm-quote-ico" aria-hidden="true">' +
			iconSvg('quote') +
			'</span>' +
			'<span class="tm-quote-body"><b>' +
			escapeHtml(whoVal) +
			'</b>' +
			escapeHtml(plainPreview(tm.content, 140)) +
			'</span></button>'
		);
	}

	// Words an assistant may use to address the owner (teams.owner_tags). Such mentions are highlighted and
	// flag the message as asking the owner.
	function ownerTagList() {
		return String(tr('teams.owner_tags') || '')
			.split(',')
			.concat([tr('teams.owner')])
			.map(function (it) {
				return String(it || '').trim();
			})
			.filter(function (it) {
				return it && it !== 'teams.owner_tags' && it !== 'teams.owner';
			});
	}
	function markMentions(htmlText, memberList) {
		var nameList = [];
		ownerTagList().forEach(function (cnt) {
			nameList.push({ n: cnt, me: true });
		});
		(memberList || []).forEach(function (msg) {
			[msg.name, msg.slug].forEach(function (cnt) {
				cnt = String(cnt || '').trim();
				if (cnt) nameList.push({ n: cnt, me: false });
			});
		});
		nameList.sort(function (item, other) {
			return other.n.length - item.n.length;
		});
		var meVal = false;
		var rxVal = new RegExp(
			'@(' +
				nameList
					.map(function (it) {
						return escapeHtml(it.n).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
					})
					.join('|') +
				')(?![\\p{L}\\p{M}\\p{N}_])',
			'giu',
		);
		// Rewrite only the text between tags, never attributes or link targets.
		var result = String(htmlText)
			.split(/(<[^>]*>)/)
			.map(function (piece) {
				if (!piece || piece.charAt(0) === '<') return piece;
				return piece.replace(rxVal, function (everything, nameText) {
					var lowered = nameText.toLowerCase();
					var isOwnerMsg = nameList.some(function (it) {
						return it.me && escapeHtml(it.n).toLowerCase() === lowered;
					});
					if (isOwnerMsg) meVal = true;
					return (
						'<span class="tm-at' + (isOwnerMsg ? ' tm-at-me' : '') + '">' + everything + '</span>'
					);
				});
			})
			.join('');
		return { html: result, me: meVal };
	}

	// `open` is true once the owner expanded a long message; it survives list redraws.
	function bodyHtml(msg, isMine, open) {
		var textVal = String(msg.content == null ? '' : msg.content);
		if (isMine) {
			var quotes = quoteModule();
			var skillParts = skillSplit(textVal);
			var tm = quotes ? quotes.tach(skillParts.rest) : { quote: '', rest: skillParts.rest };
			// Attached files render as chips; the stored "paperclip" line meant for team turns is hidden.
			var fileList = ((msg.meta || {}).files || []).filter(function (fileObj) {
				return fileObj && fileObj.path;
			});
			var restText = fileList.length
				? tm.rest.replace(/(?:\n\n)?\uD83D\uDCCE [^\n]*$/, '')
				: tm.rest;
			// Long messages fold to ten lines behind "Show more", as in chat-acts.js.
			var acts = msgActions();
			var isLong = !!(acts && acts.isLongText && acts.isLongText(restText));
			return (
				skillChipMarkup(skillParts.slug) +
				(tm.quote ? quoteMarkup(tm.quote) : '') +
				(restText
					? '<div class="tm-text utext' +
						(isLong && !open ? ' clamped' : '') +
						'">' +
						escapeHtml(restText).replace(/\n/g, '<br>') +
						'</div>' +
						(isLong ? acts.clampButtonHtml(!!open) : '')
					: '') +
				(fileList.length
					? '<div class="tm-files">' +
						fileList
							.map(function (fileObj) {
								return fileChipHtml(fileObj, msg.ts);
							})
							.join('') +
						'</div>'
					: '')
			);
		}
		var mandate = typeof window !== 'undefined' && window.mdToHtml;
		if (mandate) {
			// The message time versions its pictures, so an image overwritten under the same name shows fresh in newer
			// messages instead of a cached copy.
			try {
				return (
					'<div class="tm-text msg-naota tm-mdwrap"><div class="bubble">' +
					mandate(textVal, currentBrain(), msg.ts ? { anhV: String(msg.ts) } : undefined) +
					'</div></div>'
				);
			} catch (ev) {}
		}
		return '<div class="tm-text">' + escapeHtml(textVal).replace(/\n/g, '<br>') + '</div>';
	}

	function fileRawUrl(pathText) {
		return '/files/raw?brain=' + qv(currentBrain()) + '&path=' + qv(pathText);
	}
	// Chip for a file attached to an owner message. Pictures open in the shared lightbox and degrade to the
	// "not available" box when gone. `versionVal` (message time) busts the browser cache.
	function fileChipHtml(fileObj, versionVal) {
		var imageEl = !!fileObj.image || /\.(png|jpe?g|gif|webp)$/i.test(String(fileObj.path || ''));
		var urlText = fileRawUrl(fileObj.path) + (versionVal ? '&v=' + qv(String(versionVal)) : '');
		var nameText = fileObj.name || fileObj.path;
		if (imageEl) {
			return (
				'<a class="tm-file is-img nt-img-link" href="' +
				escapeHtml(urlText) +
				'" data-img-ten="' +
				escapeHtml(nameText) +
				'" target="_blank" rel="noopener" title="' +
				escapeHtml(tr('chat.att_zoom')) +
				'"><img src="' +
				escapeHtml(urlText) +
				'" alt="' +
				escapeHtml(nameText) +
				'" loading="lazy" onerror="ntImgGone(this)"><span>' +
				escapeHtml(nameText) +
				'</span></a>'
			);
		}
		return (
			'<a class="tm-file" href="' +
			escapeHtml(urlText) +
			'" target="_blank" rel="noopener" title="' +
			escapeHtml(nameText) +
			'">' +
			iconSvg('file-text') +
			'<span>' +
			escapeHtml(nameText) +
			'</span></a>'
		);
	}

	// Skill invocation block "[SKILL: slug\n...]\n\n" written by chat-slash.js in front of the owner's words.
	// The server feeds that skill to every member turn; the chat shows only the words plus a "/slug" chip.
	var SKILL_PREFIX = /^\[SKILL: ([A-Za-z0-9_-]+)\n[^\]]*\]\n\n/;
	function skillSplit(textVal) {
		var str = String(textVal == null ? '' : textVal),
			msg = str.match(SKILL_PREFIX);
		return msg ? { slug: msg[1], rest: str.slice(msg[0].length) } : { slug: '', rest: str };
	}
	// Finds the skill a typed message calls: "/slug words" at the start, or the last known "/slug" inside a
	// sentence. Returns {cmd, rest, mid} or null. A leading slug is removed from the words; one inside a
	// sentence stays so the sentence still reads right.
	function skillCall(typedText, knownSet) {
		var listEl = (knownSet || []).map(function (it) {
			return String(it || '').toLowerCase();
		});
		var tm = String(typedText || '');
		var headEl = tm.match(/^\/([a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$/);
		if (headEl && listEl.indexOf(headEl[1].toLowerCase()) >= 0)
			return { cmd: headEl[1].toLowerCase(), rest: (headEl[2] || '').trim(), mid: false };
		// Trailing punctuation after the slug is allowed.
		var regex = /(^|\s)\/([a-zA-Z0-9_-]+)(?=[.,!?;:\u2026)\]"'\u201d]*(?:\s|$))/g,
			msg,
			match = null;
		while ((msg = regex.exec(tm)) !== null) {
			if (listEl.indexOf(msg[2].toLowerCase()) >= 0) match = msg;
		}
		if (!match) return null;
		var startVal = match.index + match[1].length;
		var restText = (tm.slice(0, startVal) + match[2] + tm.slice(startVal + 1 + match[2].length))
			.trim()
			.replace(/\s{2,}/g, ' ');
		return { cmd: match[2].toLowerCase(), rest: restText, mid: true };
	}
	function skillChipMarkup(slugVal) {
		return slugVal
			? '<span class="tm-skill-chip" title="' +
					escapeHtml(tr('teams.skill_used', { name: slugVal })) +
					'">' +
					iconSvg('sparkles') +
					'<span>/' +
					escapeHtml(slugVal) +
					'</span></span>'
			: '';
	}

	function plainPreview(textVal, cnt) {
		var quotes = quoteModule();
		var str = skillSplit(textVal).rest;
		if (quotes) str = quotes.tach(str).rest;
		// Hidden HTML-comment blocks (NAOTA_CARD, NAOTA_ASK...) never reach a preview.
		str = str.replace(/<!--[\s\S]*?-->/g, ' ').replace(/<!--[\s\S]*$/, ' ');
		// Pictures are dropped; markdown and wiki links collapse to their label.
		str = str
			.replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
			.replace(/!\[\[[^\]]*\]\]/g, ' ')
			.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
			.replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, function (item, tm, ln) {
				return ln || tm;
			});
		return quotes
			? quotes.xemTruoc(str, cnt || 160)
			: str
					.replace(/\s+/g, ' ')
					.trim()
					.slice(0, cnt || 160);
	}

	function initialState(nameText) {
		var str = String(nameText || '?').trim();
		return str ? str.charAt(0).toUpperCase() : '?';
	}

	// Stable avatar colour (one of 8) derived from the name.
	function avatarClass(nameText) {
		var str = String(nameText || ''),
			markup = 0;
		for (var idx = 0; idx < str.length; idx++) markup = (markup * 31 + str.charCodeAt(idx)) % 997;
		return 'tm-ava tm-ava-c' + (markup % 8);
	}

	function avatarMarkup(nameText) {
		return (
			'<span class="' +
			avatarClass(nameText) +
			'" aria-hidden="true">' +
			escapeHtml(initialState(nameText)) +
			'</span>'
		);
	}

	// Assistant avatar drawn by NaotaAvatar from slug and chosen picture, same as other pages. Without the
	// drawer (node tests) fall back to an initial on a coloured disc.
	function agentAvatarMarkup(msg, sizeVal) {
		msg = msg || {};
		var avatarUi = typeof window !== 'undefined' && window.NaotaAvatar;
		// An author whose identity can no longer be confirmed gets a picture seeded from its own key, not from the
		// slug that may now belong to someone else.
		if (avatarUi && avatarUi.html && msg.slug) {
			return (
				'<span class="tm-face" aria-hidden="true">' +
				avatarUi.html(
					{ slug: msg.avatar_seed || msg.slug, avatar: msg.avatar || undefined },
					sizeVal || 28,
				) +
				'</span>'
			);
		}
		return avatarMarkup(msg.name || msg.slug);
	}

	// Faces for the team picture: list rows already carry `faces` and `member_count`; the chat header derives
	// them from active members, leader first.
	function facesFor(tm) {
		if (tm.faces)
			return {
				faces: tm.faces,
				count: tm.member_count != null ? Number(tm.member_count) : tm.faces.length,
			};
		var applyResult = (tm.members || []).filter(function (msg) {
			return !msg.status || msg.status === 'active';
		});
		var leaderMember = applyResult.filter(function (msg) {
			return msg.agent_key === tm.leader_key;
		});
		applyResult = leaderMember.concat(
			applyResult.filter(function (msg) {
				return msg.agent_key !== tm.leader_key;
			}),
		);
		return { faces: applyResult.slice(0, 4), count: applyResult.length };
	}

	// Team picture: a collage of member faces (1, 2 diagonal, 3 triangle, 2x2 grid, "+N" past four, "99+" cap),
	// or the team initial when empty. An uploaded picture (server-named hash + extension) replaces the collage.
	var OWNER_NAMES = /^[0-9a-f]{20}\.(png|jpg|webp|gif)$/;
	function teamAvatarHtml(tm, boxEl) {
		tm = tm || {};
		boxEl = boxEl || 44;
		if (typeof tm.avatar_image === 'string' && OWNER_NAMES.test(tm.avatar_image)) {
			return (
				'<span class="tm-gava tm-gava-img" style="--gava:' +
				boxEl +
				'px" aria-hidden="true"><img src="/avatars/' +
				escapeHtml(tm.avatar_image) +
				'" alt="" loading="lazy" decoding="async" draggable="false"></span>'
			);
		}
		var fileObj = facesFor(tm);
		if (!fileObj.faces.length) return avatarMarkup(tm.name);
		var hasMore = fileObj.count > 4 ? fileObj.count - 3 : 0;
		var shownList = hasMore ? fileObj.faces.slice(0, 3) : fileObj.faces.slice(0, 4);
		var cnt = hasMore ? 4 : shownList.length;
		var sizeVal = Math.round(boxEl * [1, 1, 0.64, 0.56, 0.5][cnt]);
		return (
			'<span class="tm-gava tm-gava-' +
			cnt +
			'" style="--gava:' +
			boxEl +
			'px;--face:' +
			sizeVal +
			'px" aria-hidden="true">' +
			shownList
				.map(function (it) {
					return agentAvatarMarkup(it, sizeVal);
				})
				.join('') +
			(hasMore
				? '<span class="tm-gava-more">' + (hasMore > 99 ? '99+' : '+' + hasMore) + '</span>'
				: '') +
			'</span>'
		);
	}

	function findMember(memberList, keyName) {
		for (var idx = 0; idx < (memberList || []).length; idx++)
			if (memberList[idx].agent_key === keyName) return memberList[idx];
		return null;
	}

	function displayName(memberList, keyName) {
		var msg = findMember(memberList, keyName);
		return msg ? msg.name || msg.slug || keyName : keyName;
	}

	function twoDigits(cnt) {
		return (cnt < 10 ? '0' : '') + cnt;
	}

	// Compact time for the list: "14:05" today, "13/10" otherwise.
	function timeShort(tsVal, nowMs) {
		if (!tsVal) return '';
		var data = new Date(Number(tsVal) * 1000),
			cnt = new Date(nowMs === undefined ? Date.now() : Number(nowMs) * 1000);
		if (
			data.getFullYear() === cnt.getFullYear() &&
			data.getMonth() === cnt.getMonth() &&
			data.getDate() === cnt.getDate()
		) {
			return twoDigits(data.getHours()) + ':' + twoDigits(data.getMinutes());
		}
		return twoDigits(data.getDate()) + '/' + twoDigits(data.getMonth() + 1);
	}

	// ---- team list ----

	function guideMarkup() {
		return (
			'<div class="tm-guide"><strong>' +
			escapeHtml(tr('teams.guide_title')) +
			'</strong><ol>' +
			['teams.guide_1', 'teams.guide_2', 'teams.guide_3']
				.map(function (key) {
					return '<li>' + escapeHtml(tr(key)) + '</li>';
				})
				.join('') +
			'</ol><button type="button" class="ws-btn tm-primary tm-new">' +
			iconSvg('plus') +
			escapeHtml(tr('teams.create_title')) +
			'</button></div>'
		);
	}

	function teamBadgeMarkup(tm) {
		var ctr = tm.counts || {};
		if (tm.status === 'archived')
			return '<span class="tm-badge">' + escapeHtml(tr('teams.status_archived')) + '</span>';
		if (ctr.blocked)
			return (
				'<span class="tm-badge tm-badge-owner">' + escapeHtml(tr('teams.needs_you')) + '</span>'
			);
		if (tm.status === 'paused')
			return '<span class="tm-badge">' + escapeHtml(tr('teams.status_paused')) + '</span>';
		if (ctr.running)
			return (
				'<span class="tm-badge tm-badge-run">' + escapeHtml(tr('teams.badge_running')) + '</span>'
			);
		return '';
	}

	// Unread badge: assistant/system messages since the owner last read, plus an @ when one calls the owner.
	// The team on screen shows nothing; a muted team keeps a grey count.
	function isSeeing(tm, currentId) {
		return (
			tm.team_id === currentId &&
			(typeof document === 'undefined' || document.visibilityState !== 'hidden')
		);
	}
	function unreadFor(tm, currentId) {
		var unreadObj = tm.unread || {};
		return isSeeing(tm, currentId)
			? { n: 0, at: 0 }
			: { n: Number(unreadObj.n) || 0, at: Number(unreadObj.at) || 0 };
	}
	function unreadHtml(tm, currentId) {
		var unreadObj = unreadFor(tm, currentId);
		// Separate class from the in-message "tm-at" so the round badge style does not squash mentions.
		return (
			(unreadObj.at
				? '<span class="tm-at-badge" title="' +
					escapeHtml(tr('teams.calls_you')) +
					'" aria-label="' +
					escapeHtml(tr('teams.calls_you')) +
					'">@</span>'
				: '') +
			(unreadObj.n
				? '<span class="notification-badge tm-unread' +
					(tm.muted ? ' is-muted' : '') +
					'" title="' +
					escapeHtml(tr('teams.unread_n', { n: unreadObj.n })) +
					'">' +
					(unreadObj.n > 99 ? '99+' : String(unreadObj.n)) +
					'</span>'
				: '')
		);
	}

	// Header subtitle "You + N assistants · X coordinating"; counts active assistants only.
	function headLine(tm) {
		var cnt = (tm.members || []).filter(function (msg) {
			return !msg.status || msg.status === 'active';
		}).length;
		var whoVal = tr('teams.head_people', { n: cnt });
		return (
			whoVal +
			' · ' +
			(tm.leader_key
				? tr('teams.head_leader', { name: displayName(tm.members, tm.leader_key) })
				: tr('teams.no_leader_short'))
		);
	}

	function previewText(tm, memberList) {
		var lastItem = tm.last;
		if (!lastItem || !lastItem.text) return tr('teams.no_messages');
		var whoVal =
			lastItem.author_kind === 'owner'
				? tr('teams.you')
				: lastItem.author_kind === 'agent'
					? lastItem.author || ''
					: '';
		return (whoVal ? whoVal + ': ' : '') + plainPreview(lastItem.text, 120);
	}

	// Inline rename box: Enter saves, Escape cancels, blur saves.
	function renameInputMarkup(tm) {
		return (
			'<input class="tm-rename-input" data-rename-for="' +
			escapeHtml(tm.team_id) +
			'" value="' +
			escapeHtml(tm.name) +
			'" maxlength="80" ' +
			'aria-label="' +
			escapeHtml(tr('teams.rename')) +
			'" enterkeyhint="done">'
		);
	}

	// ---- tags ---- Teams sharing a project can share a tag. The filter bar, dropdown and picker are the
	// Partners page widgets from tag-picker.js; a row's tags appear in its tooltip. The server normalises tags
	// (team_store.clean_tags).
	var TAG_NONE = '\u0001none'; // sentinel for "untagged", same as the Partners page

	function tagStoreKey(str) {
		var val = String(str == null ? '' : str);
		try {
			val = val.normalize('NFC');
		} catch (ev) {}
		return val.toLowerCase();
	}

	// Distinct tags across teams (case-insensitive) with their team counts, sorted by name.
	function allTags(teamList) {
		var seenMap = {},
			result = [];
		(teamList || []).forEach(function (tm) {
			(tm.tags || []).forEach(function (grp) {
				var key = tagStoreKey(grp);
				if (!Object.prototype.hasOwnProperty.call(seenMap, key)) {
					seenMap[key] = { ten: grp, key: key, n: 0 };
					result.push(seenMap[key]);
				}
				seenMap[key].n++;
			});
		});
		return orderTags(result);
	}
	// Tag order chosen by the owner in reorder-dialog.js, or alphabetical.
	function orderTags(listEl) {
		var REORDER = typeof window !== 'undefined' && window.NaotaReorder;
		return REORDER
			? REORDER.sortTags(
					listEl,
					'tags_teams',
					function (grp) {
						return grp.key;
					},
					function (grp) {
						return grp.ten;
					},
				)
			: listEl.sort(function (item, other) {
					return item.ten.localeCompare(other.ten, 'vi');
				});
	}
	function moveTags(tagList) {
		var REORDER = window.NaotaReorder;
		REORDER.open({
			title: tr('reorder.title_tags'),
			items: tagList.map(function (grp) {
				return { id: grp.key, label: grp.ten, icon: 'tag' };
			}),
			save: function (keyList) {
				return REORDER.saveTags('tags_teams', keyList);
			},
		});
	}

	function tagged(tm, keyName) {
		return (tm.tags || []).some(function (grp) {
			return tagStoreKey(grp) === keyName;
		});
	}

	function filterTeams(teamList, keyName) {
		if (!keyName) return teamList || [];
		if (keyName === TAG_NONE)
			return (teamList || []).filter(function (tm) {
				return !(tm.tags || []).length;
			});
		return (teamList || []).filter(function (tm) {
			return tagged(tm, keyName);
		});
	}

	function tagLabelText(teamList, keyName) {
		if (!keyName) return tr('teams.tags_all');
		if (keyName === TAG_NONE) return tr('ws.tag_none');
		var grp = allTags(teamList).filter(function (it) {
			return it.key === keyName;
		})[0];
		return grp ? grp.ten : keyName;
	}

	// Filter bar above the list (NaotaTagPicker.barHtml).
	function tagBarHtml(teamList, keyName) {
		var tagUi = tagPickerModule();
		if (!tagUi) return '';
		return tagUi.barHtml({
			label: tagLabelText(teamList, keyName),
			icon: !keyName ? 'layers' : keyName === TAG_NONE ? 'circle' : 'tag',
			canClear: !!keyName,
			pickTitle: tr('teams.tag_pick_title'),
			clearTitle: tr('ws.tag_clear_title'),
		});
	}

	// Entries for the filter dropdown (NaotaChatSide.menu).
	function tagMenuRows(teamList, keyName, pickVal) {
		var tagList = allTags(teamList);
		var noneVal = (teamList || []).filter(function (tm) {
			return !(tm.tags || []).length;
		}).length;
		var rowList = [
			{
				label: tr('teams.tags_all'),
				icon: 'layers',
				right: String((teamList || []).length),
				on: !keyName,
				run: function () {
					pickVal('');
				},
			},
			{
				label: tr('ws.tag_none'),
				icon: 'circle',
				right: String(noneVal),
				on: keyName === TAG_NONE,
				run: function () {
					pickVal(TAG_NONE);
				},
			},
		];
		if (tagList.length) rowList.push({ sep: true });
		tagList.forEach(function (grp) {
			rowList.push({
				label: grp.ten,
				icon: 'tag',
				right: String(grp.n),
				on: keyName === grp.key,
				run: function () {
					pickVal(grp.key);
				},
			});
		});
		if (tagList.length > 1 && typeof window !== 'undefined' && window.NaotaReorder) {
			rowList.push({ sep: true });
			rowList.push({
				label: tr('reorder.menu_tags'),
				icon: 'arrow-up-down',
				run: function () {
					moveTags(tagList);
				},
			});
		}
		return rowList;
	}

	// Entries for a row's "Tag" picker: all known tags plus the team's own, checked when set.
	function tagPickRows(teamObj, teamList) {
		var isMine = {},
			result = [];
		(teamObj.tags || []).forEach(function (grp) {
			isMine[tagStoreKey(grp)] = grp;
		});
		var seenMap = {};
		allTags(teamList).forEach(function (grp) {
			seenMap[grp.key] = 1;
			result.push({ ten: grp.ten, key: grp.key, on: !!isMine[grp.key] });
		});
		Object.keys(isMine).forEach(function (key) {
			if (!seenMap[key]) result.push({ ten: isMine[key], key: key, on: true });
		});
		return orderTags(result);
	}

	function tagPickerModule() {
		if (typeof window !== 'undefined' && window.NaotaTagPicker) return window.NaotaTagPicker;
		try {
			return require('./tag-picker.js');
		} catch (ev) {
			return null;
		}
	}

	// Team the owner used most recently, by owner_at; older teams fall back to last message time, then update
	// time.
	function lastWorkedTeam(teamList) {
		var bestMatch = null,
			bestIndex = -1;
		(teamList || []).forEach(function (tm) {
			var atPos = Number(tm.owner_at) || 0;
			var rankVal = atPos ? 2e12 + atPos : Number((tm.last || {}).ts || tm.updated_at || 0);
			if (rankVal > bestIndex) {
				bestIndex = rankVal;
				bestMatch = tm;
			}
		});
		return bestMatch;
	}

	// `menuIdent`: team whose row menu is open (… button, long press, right click). `isRenaming`: team being
	// renamed in place.
	function teamListHtml(teamList, currentId, nowMs, menuIdent, isRenaming, tagModeVal) {
		if (!teamList || !teamList.length) return guideMarkup();
		return teamList
			.map(function (tm) {
				var isOn = tm.team_id === currentId;
				var lastItem = tm.last || {};
				var isPinned = !!tm.pinned_at;
				var ident = escapeHtml(tm.team_id);
				if (isRenaming === tm.team_id) {
					return (
						'<div class="tm-team-wrap"><div class="tm-team tm-team-edit">' +
						teamAvatarHtml(tm, 44) +
						renameInputMarkup(tm) +
						'</div></div>'
					);
				}
				var pinVal = isPinned
					? '<span class="tm-pinned" title="' +
						escapeHtml(tr('teams.pinned')) +
						'" aria-label="' +
						escapeHtml(tr('teams.pinned')) +
						'">' +
						iconSvg('pin') +
						'</span>'
					: '';
				var muted = tm.muted
					? '<span class="tm-muted" title="' +
						escapeHtml(tr('teams.muted')) +
						'" aria-label="' +
						escapeHtml(tr('teams.muted')) +
						'">' +
						iconSvg('bell-off') +
						'</span>'
					: '';
				var unreadVal = unreadHtml(tm, currentId);
				var open = menuIdent === tm.team_id;
				// The Tag entry opens the shared tag picker inside this menu.
				var pickerObj = open && tagModeVal === tm.team_id && tagPickerModule();
				var menuEl = !open
					? ''
					: pickerObj
						? '<div class="tm-row-menu tm-tag-menu" role="menu" aria-label="' +
							escapeHtml(tr('ws.tag_menu')) +
							'">' +
							// Suggestions span all teams, not just the filtered ones.
							pickerObj.pickerHtml(
								tagPickRows(
									tm,
									state && state.teams && state.teams.length ? state.teams : teamList,
								),
							) +
							'</div>'
						: '<div class="tm-row-menu" role="menu" aria-label="' +
							escapeHtml(tr('teams.row_menu')) +
							'">' +
							'<button type="button" role="menuitem" data-pin-team="' +
							ident +
							'" data-on="' +
							(isPinned ? '0' : '1') +
							'">' +
							iconSvg('pin') +
							escapeHtml(tr(isPinned ? 'teams.unpin_team' : 'teams.pin_team')) +
							'</button>' +
							'<button type="button" role="menuitem" data-tag-team="' +
							ident +
							'">' +
							iconSvg('tag') +
							escapeHtml(tr('ws.tag_menu')) +
							'</button>' +
							// per-team notification mute
							'<button type="button" role="menuitem" data-mute-team="' +
							ident +
							'" data-on="' +
							(tm.muted ? '0' : '1') +
							'">' +
							iconSvg(tm.muted ? 'bell' : 'bell-off') +
							escapeHtml(tr(tm.muted ? 'teams.unmute_team' : 'teams.mute_team')) +
							'</button>' +
							'<button type="button" role="menuitem" data-rename-team="' +
							ident +
							'">' +
							iconSvg('pencil') +
							escapeHtml(tr('teams.rename')) +
							'</button>' +
							// export the whole team as one bundle (server/team_bundle.py)
							'<button type="button" role="menuitem" data-share-team="' +
							ident +
							'">' +
							iconSvg('share-2') +
							escapeHtml(tr('teams.share_team')) +
							'</button>' +
							'<button type="button" role="menuitem" class="tm-danger" data-delete-team="' +
							ident +
							'">' +
							iconSvg('trash-2') +
							escapeHtml(tr('teams.delete_team')) +
							'</button></div>';
				var tagTipText = (tm.tags || []).length
					? ' title="' +
						escapeHtml(tm.name + '\n' + tr('teams.tags_title') + ': ' + tm.tags.join(', ')) +
						'"'
					: '';
				return (
					'<div class="tm-team-wrap' +
					(open ? ' is-menu' : '') +
					'"><button type="button" class="tm-team' +
					(unreadVal ? ' has-unread' : '') +
					'" data-team="' +
					ident +
					'"' +
					(isOn ? ' aria-current="true"' : '') +
					tagTipText +
					'>' +
					teamAvatarHtml(tm, 44) +
					(unreadVal ? '<span class="tm-mini-unread">' + unreadVal + '</span>' : '') +
					'<span class="tm-team-main"><span class="tm-team-top"><span class="tm-team-name">' +
					escapeHtml(tm.name) +
					'</span>' +
					pinVal +
					muted +
					'<span class="tm-team-time">' +
					escapeHtml(timeShort(lastItem.ts || tm.updated_at, nowMs)) +
					'</span></span>' +
					'<span class="tm-team-bottom"><span class="tm-team-sub">' +
					escapeHtml(previewText(tm)) +
					'</span>' +
					teamBadgeMarkup(tm) +
					unreadVal +
					'</span></span></button>' +
					'<button type="button" class="tm-row-more" data-row-menu="' +
					ident +
					'" aria-haspopup="menu" aria-expanded="' +
					(open ? 'true' : 'false') +
					'" aria-label="' +
					escapeHtml(tr('teams.row_menu')) +
					'" title="' +
					escapeHtml(tr('teams.row_menu')) +
					'">' +
					iconSvg('ellipsis') +
					'</button>' +
					menuEl +
					'</div>'
				);
			})
			.join('');
	}

	// ---- messages ---- Per-reply outcome under an owner message: queued, answering, or failed with a reason
	// and Retry. Successful replies are not labelled because the answer sits right below.
	var REPLY_REASON_KEYS = {
		engine_unavailable: 'teams.reply.why.engine_unavailable',
		engine: 'teams.reply.why.engine',
		cap: 'teams.reply.why.cap',
		busy: 'teams.reply.why.busy',
		team_paused: 'teams.reply.why.team_paused',
		member_left: 'teams.reply.why.member_left',
		restart: 'teams.reply.why.restart',
		interrupted: 'teams.reply.why.interrupted',
		internal: 'teams.reply.why.internal',
		leader_changed: 'teams.reply.why.leader_changed',
		superseded: 'teams.reply.why.superseded',
		lease_lost: 'teams.reply.why.lease_lost',
		timeout: 'teams.reply.why.timeout',
		auth: 'teams.reply.why.auth',
		no_leader: 'teams.reply.why.no_leader',
		server_ceiling: 'teams.reply.why.server_ceiling',
	};
	var STUCK_QUEUE_SECONDS = 600; // mirrors team_store.STUCK_QUEUED_S; past this a queued reply offers Retry
	var LEADER_POSITION = '__leader__'; // mirrors team_runner.LEADER_SLOT: message sent while no leader was set

	// Extra fix-it action per failure kind besides Retry: model or login trouble opens the assistant settings
	// or Models page; a missing leader opens the member list.
	function replyActionList(it, context) {
		var result = [];
		var slugVal = (findMember(context.members, it.agent_key) || {}).slug || '';
		if (it.reason === 'auth') result.push({ act: 'models', key: 'teams.reply.act.models' });
		if (
			(it.reason === 'engine' ||
				it.reason === 'engine_unavailable' ||
				it.reason === 'timeout' ||
				it.reason === 'auth') &&
			slugVal
		) {
			result.push({ act: 'agent', key: 'teams.reply.act.agent', slug: slugVal });
		}
		// No limit numbers left to raise, so Retry is the only way forward here.
		if (
			it.reason === 'no_leader' ||
			(it.reason === 'member_left' && context.leaderKey === it.agent_key) ||
			it.reason === 'leader_changed'
		) {
			result.push({ act: 'leader', key: 'teams.reply.act.leader' });
		}
		if (it.reason === 'team_paused') result.push({ act: 'resume', key: 'teams.reply.act.resume' });
		return result
			.map(function (item) {
				return (
					'<button type="button" class="ws-btn tm-reply-act" data-reply-act="' +
					escapeHtml(item.act) +
					'"' +
					(item.slug ? ' data-slug="' + escapeHtml(item.slug) + '"' : '') +
					'>' +
					escapeHtml(tr(item.key)) +
					'</button>'
				);
			})
			.join('');
	}

	function replyStatusHtml(msg, context) {
		// A reply merged into a later answer keeps one quiet line so the owner knows it was read.
		var rowList = (msg.replies || []).filter(function (it) {
			return it.status !== 'done' || it.reason === 'merged';
		});
		if (!rowList.length) return '';
		var isRetrying = (context && context.retrying) || {};
		return (
			'<div class="tm-replies">' +
			rowList
				.map(function (it) {
					var slotVal = it.agent_key === LEADER_POSITION;
					// Members who left are resolved through the author book before falling back to the raw key.
					var msgItem =
						findMember(context.members, it.agent_key) || (context.authors || {})[it.agent_key];
					var whoVal = slotVal
						? tr('teams.reply.leader_slot')
						: (msgItem && (msgItem.name || msgItem.slug)) || it.agent_key;
					var faceEl = slotVal
						? ''
						: agentAvatarMarkup(
								findMember(context.members, it.agent_key) ||
									(context.authors || {})[it.agent_key] || { name: whoVal },
								20,
							);
					var isBusy = isRetrying[msg.id + '|' + it.agent_key];
					var retryButton =
						'<button type="button" class="ws-btn tm-reply-retry" data-retry="' +
						escapeHtml(msg.id) +
						'" data-retry-key="' +
						escapeHtml(it.agent_key) +
						'"' +
						(isBusy ? ' disabled' : '') +
						'>' +
						iconSvg('rotate-cw') +
						escapeHtml(tr(isBusy ? 'teams.reply.retrying' : 'teams.reply.retry')) +
						'</button>';
					if (it.status === 'error') {
						var whyVal = REPLY_REASON_KEYS[it.reason] || 'teams.reply.why.unknown';
						var detailText =
							it.detail && it.reason !== 'timeout' && it.reason !== 'no_leader'
								? '<span class="tm-reply-detail">' +
									escapeHtml(String(it.detail).slice(0, 200)) +
									'</span>'
								: '';
						var whyLabel =
							it.reason === 'timeout' ? tr(whyVal, { n: it.detail || '?' }) : tr(whyVal);
						// A departed member cannot be retried.
						var retryAllowed = it.reason !== 'member_left';
						return (
							'<div class="tm-reply tm-reply-error" role="status">' +
							faceEl +
							'<span class="tm-reply-main"><b>' +
							escapeHtml(whoVal) +
							'</b> ' +
							escapeHtml(tr(slotVal ? 'teams.reply.error_slot' : 'teams.reply.error')) +
							': ' +
							escapeHtml(whyLabel) +
							detailText +
							'</span>' +
							'<span class="tm-reply-acts">' +
							replyActionList(it, context) +
							(retryAllowed ? retryButton : '') +
							'</span></div>'
						);
					}
					if (it.status === 'done') {
						return (
							'<div class="tm-reply tm-reply-merged" role="status">' +
							faceEl +
							'<span class="tm-reply-main"><b>' +
							escapeHtml(whoVal) +
							'</b> ' +
							escapeHtml(tr('teams.reply.merged')) +
							'</span></div>'
						);
					}
					var isAnswering = it.status === 'running' && it.reason === 'answering';
					var wasSteered = it.status === 'running' && it.reason === 'steered';
					var isWaiting = it.status === 'running' && it.reason === 'waiting_busy';
					var isStuck =
						it.status === 'queued' &&
						it.updated_at &&
						Date.now() / 1000 - Number(it.updated_at) > STUCK_QUEUE_SECONDS;
					if (isStuck) {
						return (
							'<div class="tm-reply tm-reply-error" role="status">' +
							faceEl +
							'<span class="tm-reply-main"><b>' +
							escapeHtml(whoVal) +
							'</b> ' +
							escapeHtml(tr('teams.reply.stuck')) +
							'</span><span class="tm-reply-acts">' +
							retryButton +
							'</span></div>'
						);
					}
					var labelText = isAnswering
						? tr('teams.reply.answering')
						: wasSteered
							? tr('teams.reply.steered')
							: isWaiting
								? it.detail
									? tr('teams.reply.waiting_busy_in', { team: it.detail })
									: tr('teams.reply.waiting_busy')
								: tr('teams.reply.queued');
					return (
						'<div class="tm-reply tm-reply-' +
						(isAnswering ? 'answering' : 'queued') +
						'" role="status">' +
						faceEl +
						'<span class="tm-reply-main"><b>' +
						escapeHtml(whoVal) +
						'</b> ' +
						escapeHtml(labelText) +
						'<span class="tm-dots" aria-hidden="true"><i></i><i></i><i></i></span></span></div>'
					);
				})
				.join('') +
			'</div>'
		);
	}

	function messageHtml(msg, context) {
		context = context || {};
		var metaObj = msg.meta || {};
		var open =
			context.picker !== undefined &&
			context.picker !== null &&
			Number(context.picker) === Number(msg.id);
		var match =
			context.jumped !== undefined &&
			context.jumped !== null &&
			Number(context.jumped) === Number(msg.id);
		if (
			msg.author_kind !== 'owner' &&
			msg.author_kind !== 'agent' &&
			metaObj.kind === 'approval_request' &&
			metaObj.approval
		) {
			return approvalCardHtml(msg);
		}
		if (
			msg.author_kind !== 'owner' &&
			msg.author_kind !== 'agent' &&
			metaObj.kind === 'mandate_opportunity' &&
			metaObj.opportunity
		) {
			return opportunityCardHtml(msg);
		}
		if (
			msg.author_kind !== 'owner' &&
			msg.author_kind !== 'agent' &&
			metaObj.kind === 'acceptance_review' &&
			metaObj.acceptance
		) {
			return acceptanceCardHtml(msg);
		}
		if (msg.author_kind !== 'owner' && msg.author_kind !== 'agent') {
			return (
				'<div class="tm-sys' +
				(match ? ' tm-msg-hit' : '') +
				'" data-mid="' +
				escapeHtml(msg.id) +
				'">' +
				escapeHtml(msg.content).replace(/\n/g, '<br>') +
				'</div>'
			);
		}
		var isMine = msg.author_kind === 'owner';
		// Author lookup: active members first, then the author book (includes departed ones) so old messages keep
		// name and picture.
		var authorMember = isMine
			? null
			: findMember(context.members, msg.author_ref) ||
				(context.authors || {})[msg.author_ref] ||
				null;
		var whoVal = isMine
			? tr('teams.owner')
			: authorMember
				? authorMember.name || authorMember.slug || msg.author_ref
				: msg.author_ref;
		var headEl = [];
		if (!isMine) headEl.push('<span class="tm-who">' + escapeHtml(whoVal) + '</span>');
		if (!isMine && metaObj.role && ROLE_LABEL_KEYS[metaObj.role])
			headEl.push(
				'<span class="tm-role">' + escapeHtml(tr(ROLE_LABEL_KEYS[metaObj.role])) + '</span>',
			);
		if (msg.task_id) {
			var titleText = (context.taskTitles || {})[msg.task_id] || msg.task_title || msg.task_id;
			headEl.push(
				'<button type="button" class="tm-tag" data-task="' +
					escapeHtml(msg.task_id) +
					'">' +
					iconSvg('list-todo') +
					'<span class="tm-tag-text">' +
					escapeHtml(tr('teams.job_tag', { title: titleText })) +
					'</span></button>',
			);
		} else if (isMine && metaObj.as_job) {
			headEl.push(
				'<span class="tm-tag tm-tag-new">' +
					iconSvg('list-todo') +
					escapeHtml(tr('teams.as_job')) +
					'</span>',
			);
		}
		// job handed over by Naota Core for the owner (naota_team op=dispatch)
		if (isMine && metaObj.via_core)
			headEl.push('<span class="tm-role">' + escapeHtml(tr('teams.via_core')) + '</span>');
		if (metaObj.job_result)
			headEl.push('<span class="tm-result">' + escapeHtml(tr('teams.job_result')) + '</span>');
		var lateList = !isMine && LATE_STATUSES.indexOf(metaObj.status) >= 0;
		var bodyEl = bodyHtml(msg, isMine, !!(context.unclamped && context.unclamped[msg.id]));
		var asksOwner = false;
		if (!isMine && msg.author_kind === 'agent') {
			var makeEl = markMentions(bodyEl, context.members);
			bodyEl = replyRefHtml(msg, context) + makeEl.html;
			asksOwner = makeEl.me || !!metaObj.asks_owner;
			if (asksOwner)
				headEl.push(
					'<span class="tm-asks">' +
						iconSvg('at-sign') +
						escapeHtml(tr('teams.asks_you')) +
						'</span>',
				);
		}
		// Only flag replies that were not applied; "done" is the norm.
		var lateLineMarkup = lateList
			? '<div class="tm-late">' +
				iconSvg('triangle-alert') +
				escapeHtml(tr(STATUS_LABEL_KEYS[metaObj.status])) +
				'</div>'
			: '';
		var noteList = (metaObj.notes || [])
			.map(function (cnt) {
				return '<div class="tm-note-line">' + escapeHtml(cnt) + '</div>';
			})
			.join('');
		// Judge hint: the server only suggests the latest silent decision; clicking opens the decision history.
		if (isMine && metaObj.judge_hint && metaObj.judge_hint.agent_key) {
			var hourMin = findMember(context.members, metaObj.judge_hint.agent_key);
			noteList +=
				'<button type="button" class="tm-note-line tm-judge-hint" data-judge-hint="' +
				escapeHtml(metaObj.judge_hint.agent_key) +
				'">' +
				escapeHtml(
					tr('judge.hint', {
						name: hourMin ? hourMin.name || hourMin.slug : metaObj.judge_hint.agent_key,
					}),
				) +
				'</button>';
		}
		var propName = '';
		if (metaObj.proposal && metaObj.proposal.title) {
			// Card state is server-side so every tab agrees. Skip rejects the suggestion; the label shows only after a
			// 200.
			var pickState =
				metaObj.proposal_status === 'accepted'
					? tr('teams.proposal_accepted')
					: metaObj.proposal_status === 'rejected'
						? tr('teams.proposal_rejected')
						: '';
			propName =
				'<div class="tm-proposal"><div>' +
				escapeHtml(tr('teams.proposal', { name: whoVal, title: metaObj.proposal.title })) +
				'</div>' +
				(pickState
					? '<div class="tm-proposal-state">' + escapeHtml(pickState) + '</div>'
					: '<div class="tm-actions"><button type="button" class="ws-btn tm-primary" data-accept="' +
						escapeHtml(msg.id) +
						'">' +
						escapeHtml(tr('teams.proposal_create')) +
						'</button><button type="button" class="ws-btn" data-skip="' +
						escapeHtml(msg.id) +
						'">' +
						escapeHtml(tr('teams.proposal_skip')) +
						'</button></div>') +
				'</div>';
		}
		// A pinned decision's label doubles as the unpin button; unpinned messages offer Pin in hover actions and
		// the sheet.
		var decisionMeta = metaObj.decision
			? '<button type="button" class="tm-decision" data-decision="' +
				escapeHtml(msg.id) +
				'" data-on="0" title="' +
				escapeHtml(tr('teams.decision_unpin')) +
				'">' +
				iconSvg('pin') +
				escapeHtml(tr('teams.decision_pinned')) +
				'</button>'
			: '';
		var footer = decisionMeta;
		// Leader and member reactions: one read-only pill on the bubble edge; hover or tap lists who reacted. On
		// assistant bubbles it sits left of the owner's corner.
		var agentPattern = jobReplies.agentChipsHtml(msg.agent_reactions, { prefix: 'tm' });
		var cornerEl = isMine
			? ''
			: reactCornerHtml(
					msg,
					context.lastAgent !== undefined &&
						context.lastAgent !== null &&
						Number(context.lastAgent) === Number(msg.id),
				);
		var className =
			'tm-msg' +
			(isMine ? ' tm-msg-owner' : ' tm-msg-agent') +
			(lateList ? ' tm-msg-late' : '') +
			(asksOwner ? ' tm-msg-asks' : '') +
			(metaObj.job_result ? ' tm-msg-result' : '') +
			(match ? ' tm-msg-hit' : '') +
			(open ? ' is-sheet' : '');
		var bubbleEl =
			'<div class="tm-bubble">' +
			(headEl.length ? '<div class="tm-head">' + headEl.join('') + '</div>' : '') +
			bodyEl +
			lateLineMarkup +
			noteList +
			propName +
			(footer ? '<div class="tm-foot">' + footer + '</div>' : '') +
			agentPattern +
			cornerEl +
			'</div>';
		// Clicking an assistant's picture opens its settings in place.
		var faceEl = '';
		if (!isMine) {
			var slugVal = authorMember && !authorMember.avatar_seed ? authorMember.slug : '';
			faceEl = slugVal
				? '<button type="button" class="tm-face-btn" data-agent-edit="' +
					escapeHtml(slugVal) +
					'" aria-label="' +
					escapeHtml(tr('teams.agent_settings', { name: whoVal })) +
					'" title="' +
					escapeHtml(tr('teams.agent_settings', { name: whoVal })) +
					'">' +
					agentAvatarMarkup(authorMember, 28) +
					'</button>'
				: agentAvatarMarkup(authorMember || { name: whoVal }, 28);
		}
		// Bubble and action row share one column so the row hugs the bubble's side.
		var column = '<div class="tm-col">' + bubbleEl + hoverActsHtml(msg) + '</div>';
		return (
			'<div class="' +
			className +
			'" data-mid="' +
			escapeHtml(msg.id) +
			'">' +
			(isMine ? column : faceEl + column) +
			(open ? sheetHtml(msg, isMine) : '') +
			'</div>' +
			(isMine ? replyStatusHtml(msg, context) : '')
		);
	}

	// ---- jobs ---- A blocked job gets one resolving button chosen by the reason: retry, continue, pick a
	// leader, and so on.
	function blockedAction(kindName) {
		if (kindName === 'cap_reached') return { act: 'extend', key: 'teams.act.extend' };
		// auto_retry has its own schedule; the button runs it immediately.
		if (kindName === 'failed' || kindName === 'no_progress' || kindName === 'auto_retry')
			return { act: 'retry', key: 'teams.act.retry' };
		if (kindName === 'interrupted') return { act: 'retry', key: 'teams.act.continue' };
		if (kindName === 'no_leader') return { act: 'leader', key: 'teams.pick_leader' };
		if (kindName === 'agent_busy_long') return { act: 'resume', key: 'teams.resume' };
		// Waiting for approval: the chat card decides, this only scrolls to it. Rejected or expired: edit the job
		// to redirect it.
		if (kindName === 'waiting_user') return { act: 'view', key: 'teams.ap.show' };
		if (kindName === 'rejected' || kindName === 'approval_expired')
			return { act: 'amend', key: 'teams.amend' };
		// Waiting for acceptance: the card decides. Out of fix rounds: edit the job and try again.
		if (kindName === 'acceptance_review') return { act: 'view', key: 'teams.acc.show' };
		if (kindName === 'acceptance_failed') return { act: 'amend', key: 'teams.amend' };
		return null;
	}

	function blockedButtonMarkup(tm) {
		var item = blockedAction(tm.block_kind || 'failed');
		if (!item) return '';
		var labelText = escapeHtml(tr(item.key));
		if (item.act === 'extend')
			return (
				'<button type="button" class="ws-btn tm-primary" data-extend="' +
				escapeHtml(tm.id) +
				'">' +
				labelText +
				'</button>'
			);
		if (item.act === 'leader')
			return (
				'<button type="button" class="ws-btn tm-primary" data-open-team="1">' +
				labelText +
				'</button>'
			);
		if (item.act === 'view')
			return (
				'<button type="button" class="ws-btn tm-primary" data-view-task="' +
				escapeHtml(tm.id) +
				'">' +
				labelText +
				'</button>'
			);
		if (item.act === 'amend')
			return (
				'<button type="button" class="ws-btn tm-primary" data-amend="' +
				escapeHtml(tm.id) +
				'">' +
				labelText +
				'</button>'
			);
		return (
			'<button type="button" class="ws-btn tm-primary" data-unblock="' +
			escapeHtml(tm.id) +
			'" data-action="' +
			item.act +
			'">' +
			labelText +
			'</button>'
		);
	}

	// ---- Jobs tab ---- One card per job modelled on the Tasks page: status icon, title (opens the job's
	// messages), meta line and up to three icon buttons. Running or waiting jobs list their steps underneath.
	// The only worded button is the way out of a job waiting on the owner.
	var JOB_PAGE_SIZE = 5;
	var STEP_STATES = {
		done: 'done',
		running: 'run',
		waiting_owner: 'ask',
		queued: 'wait',
		held: 'wait',
		waiting: 'wait',
	};
	var STATE_ICONS = {
		run: 'loader-circle',
		ask: 'circle-alert',
		done: 'circle-check',
		off: 'circle-x',
	};
	var STATE_LABEL_KEYS = {
		done: 'teams.jb.st.done',
		run: 'teams.jb.st.run',
		wait: 'teams.jb.st.wait',
		ask: 'teams.jb.st.ask',
		off: 'teams.jb.st.off',
	};

	function stepStateOf(statusVal, fallbackText) {
		return STEP_STATES[statusVal] || (statusVal ? 'off' : fallbackText || 'off');
	}

	function stateIconMarkup(stateVal) {
		if (stateVal === 'wait') return '<span class="tm-jb-ring" aria-hidden="true"></span>';
		return (
			'<span class="tm-jb-s tm-jb-s-' +
			stateVal +
			'" aria-hidden="true">' +
			iconSvg(STATE_ICONS[stateVal] || STATE_ICONS.off) +
			'</span>'
		);
	}

	function jobIconMarkup(nameText, attrList, labelText, extraInfo) {
		return (
			'<button type="button" class="tm-jb-ic' +
			(extraInfo ? ' ' + extraInfo : '') +
			'" ' +
			attrList +
			' aria-label="' +
			escapeHtml(labelText) +
			'" title="' +
			escapeHtml(labelText) +
			'">' +
			iconSvg(nameText) +
			'</button>'
		);
	}

	// "21:30" today, "14/11" another day, year added when not the current one.
	function shortTime(seconds) {
		if (!seconds) return '';
		var data = new Date(Number(seconds) * 1000),
			cnt = new Date();
		var twoVal = function (it) {
			return (it < 10 ? '0' : '') + it;
		};
		if (data.toDateString() === cnt.toDateString())
			return twoVal(data.getHours()) + ':' + twoVal(data.getMinutes());
		return (
			data.getDate() +
			'/' +
			(data.getMonth() + 1) +
			(data.getFullYear() !== cnt.getFullYear() ? '/' + data.getFullYear() : '')
		);
	}

	// End time: hour for today, "14/11, 22:31" for other days.
	function endedAtText(seconds) {
		var data = new Date(Number(seconds) * 1000);
		var twoVal = function (it) {
			return (it < 10 ? '0' : '') + it;
		};
		var hourVal = twoVal(data.getHours()) + ':' + twoVal(data.getMinutes());
		return data.toDateString() === new Date().toDateString()
			? hourVal
			: shortTime(seconds) + ', ' + hourVal;
	}

	function faceLabel(memberList, keyName) {
		var msg = findMember(memberList, keyName) || { name: keyName };
		return (
			'<span class="tm-jb-m">' +
			agentAvatarMarkup(msg, 16) +
			'<span>' +
			escapeHtml(msg.name || msg.slug || keyName) +
			'</span></span>'
		);
	}

	function metaGiven(tm) {
		return tm.created_at
			? '<span class="tm-jb-m">' +
					iconSvg('clock') +
					escapeHtml(tr('teams.jb.given', { t: shortTime(tm.created_at) })) +
					'</span>'
			: '';
	}

	// Fold state: the owner's last click wins; by default running jobs unfold and the rest stay folded.
	function jobOpenSet(tm, viewObj, defaultOn) {
		var fileObj = (viewObj.fold || {})[tm.id];
		return fileObj === undefined ? defaultOn : !!fileObj;
	}

	function jobFoldMarkup(tm, open) {
		var stepList = tm.steps || [];
		if (!stepList.length) return '';
		var isDone = stepList.filter(function (it) {
			return it.status === 'done';
		}).length;
		var labelText = tr('teams.jb.fold', { a: isDone, b: stepList.length });
		return (
			'<button type="button" class="tm-jb-fold" data-job-fold="' +
			escapeHtml(tm.id) +
			'" data-open="' +
			(open ? '1' : '0') +
			'" aria-expanded="' +
			(open ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(labelText) +
			'" title="' +
			escapeHtml(labelText) +
			'">' +
			iconSvg('list-checks') +
			isDone +
			'/' +
			stepList.length +
			iconSvg(open ? 'chevron-up' : 'chevron-down') +
			'</button>'
		);
	}

	// One line per step: state, who, role and the first lines of the assignment.
	function jobStepsMarkup(stepList, memberList, fallbackText) {
		if (!stepList || !stepList.length) return '';
		return (
			'<div class="tm-jb-steps">' +
			stepList
				.map(function (stateObj) {
					var msg = findMember(memberList, stateObj.agent_key) || { name: stateObj.agent_key };
					var stateVal = stepStateOf(stateObj.status, fallbackText);
					return (
						'<div class="tm-jb-step tm-jb-step-' +
						stateVal +
						'"><span class="tm-jb-lead" title="' +
						escapeHtml(tr(STATE_LABEL_KEYS[stateVal])) +
						'">' +
						stateIconMarkup(stateVal) +
						'</span><div class="tm-jb-stext"><span class="tm-jb-who">' +
						agentAvatarMarkup(msg, 20) +
						'<span>' +
						escapeHtml(msg.name || msg.slug || stateObj.agent_key) +
						'</span><small>' +
						escapeHtml(tr(ROLE_LABEL_KEYS[stateObj.kind] || 'teams.role.work')) +
						'</small></span>' +
						(stateObj.brief
							? '<span class="tm-jb-what">' + escapeHtml(stateObj.brief) + '</span>'
							: '') +
						'</div></div>'
					);
				})
				.join('') +
			'</div>'
		);
	}

	// Only `titleText` is plain text and escaped here; every field of `opt` is ready HTML from the caller
	// (icons included). That split keeps icons out of escaping functions (tests/python/test_icons.py).
	function jobCardMarkup(titleText, opt) {
		return (
			'<div class="tm-jb ' +
			opt.cls +
			'"><div class="tm-jb-head"><span class="tm-jb-lead">' +
			opt.lead +
			'</span>' +
			'<button type="button" class="tm-jb-title" ' +
			opt.titleAttr +
			'>' +
			escapeHtml(titleText) +
			'</button>' +
			'<span class="tm-jb-acts">' +
			(opt.icons || '') +
			'</span></div>' +
			(opt.meta ? '<div class="tm-jb-meta">' + opt.meta + '</div>' : '') +
			(opt.below || '') +
			'</div>'
		);
	}

	// ---- reply box for jobs waiting on the owner ---- A job stopped on a step gets Reply beside Retry.
	// Answer: the words go into the chat and the member redoes the step with them (POST .../answer). Ask: a
	// chat message to that member quoting why it stopped; the job keeps waiting.
	var ANSWERABLE_KINDS = ['failed', 'no_progress', 'interrupted', 'auto_retry'];
	var JOB_REPLY_DRAFT = { id: '', mode: 'answer', draft: '', cid: '' };
	var JOB_REPLY_MODES = [
		{
			id: 'answer',
			icon: 'play',
			key: 'teams.jr.mode_answer',
			ph: 'teams.jr.ph_answer',
			send: 'teams.jr.send_answer',
			sugs: ['teams.jr.sug_skip', 'teams.jr.sug_current', 'teams.jr.sug_simpler'],
		},
		{
			id: 'ask',
			icon: 'circle-help',
			key: 'teams.jr.mode_ask',
			ph: 'teams.jr.ph_ask',
			send: 'teams.jr.send_ask',
			sugs: ['teams.jr.sug_need', 'teams.jr.sug_where', 'teams.jr.sug_other'],
		},
	];

	function canAnswer(tm) {
		return ANSWERABLE_KINDS.indexOf(tm.block_kind || 'failed') >= 0;
	}

	// Member whose step stopped the job (last failed or interrupted step), or "".
	function stuckAgentName(tm) {
		var stepList = tm.steps || [];
		for (var idx = stepList.length - 1; idx >= 0; idx--) {
			if (stepList[idx].status === 'failed' || stepList[idx].status === 'interrupted')
				return stepList[idx].agent_key || '';
		}
		return '';
	}

	function jobReplyButtonMarkup(tm, open) {
		return (
			'<button type="button" class="ws-btn tm-jr-open' +
			(open ? ' tm-ap-reply-on' : '') +
			'" data-jr-open="' +
			escapeHtml(tm.id) +
			'" aria-expanded="' +
			(open ? 'true' : 'false') +
			'">' +
			iconSvg('reply') +
			'<span>' +
			escapeHtml(tr('teams.jr.reply')) +
			'</span></button>'
		);
	}

	function jobReplyMarkup(tm, uiObj, memberList) {
		var modeVal =
			JOB_REPLY_MODES.filter(function (it) {
				return it.id === uiObj.mode;
			})[0] || JOB_REPLY_MODES[0];
		var whoVal = findMember(memberList, stuckAgentName(tm));
		var segment = JOB_REPLY_MODES.map(function (it) {
			return (
				'<button type="button" role="radio" class="tm-ap-seg-b" aria-checked="' +
				(it.id === modeVal.id ? 'true' : 'false') +
				'" data-jr-mode="' +
				it.id +
				'">' +
				iconSvg(it.icon) +
				'<span>' +
				escapeHtml(tr(it.key)) +
				'</span></button>'
			);
		}).join('');
		var suggestionList = modeVal.sugs
			.map(function (key) {
				return (
					'<button type="button" class="tm-ap-sug" data-jr-sug="' +
					escapeHtml(key) +
					'">' +
					escapeHtml(tr(key)) +
					'</button>'
				);
			})
			.join('');
		var placeholder = tr(modeVal.ph, {
			name: whoVal ? whoVal.name || whoVal.slug : tr('teams.jr.member'),
		});
		return (
			'<div class="tm-ap-rp tm-jr-rp" data-jr-rp="' +
			escapeHtml(tm.id) +
			'"><div class="tm-ap-seg tm-jr-seg" role="radiogroup" aria-label="' +
			escapeHtml(tr('teams.jr.reply')) +
			'">' +
			segment +
			'</div><textarea class="tm-jr-ta" rows="3" placeholder="' +
			escapeHtml(placeholder) +
			'" aria-label="' +
			escapeHtml(placeholder) +
			'"></textarea><div class="tm-ap-sugs">' +
			suggestionList +
			'</div><div class="tm-ap-rp-foot"><button type="button" ' +
			'class="ws-btn tm-ap-cancel" data-jr-open="">' +
			escapeHtml(tr('teams.cancel')) +
			'</button><button type="button" class="ws-btn tm-ap-send" ' +
			'data-jr-send="' +
			modeVal.id +
			'" data-jr-task="' +
			escapeHtml(tm.id) +
			'">' +
			iconSvg('send') +
			'<span>' +
			escapeHtml(tr(modeVal.send)) +
			'</span></button></div></div>'
		);
	}

	// Payload for Send. Both modes quote the stop reason above the words. Answer posts to the job's answer
	// route; Ask sends a chat message to the stuck member (the leader if that member left).
	function jobReplyPayload(tm, modeVal, wordList, memberList, clientId) {
		var quotes = quoteModule();
		var reasonText = String(
			tm.block_reason ||
				tr(BLOCK_REASON_KEYS[tm.block_kind || 'failed'] || BLOCK_REASON_KEYS.failed),
		)
			.replace(/\s+/g, ' ')
			.slice(0, 400);
		var quoteObj = tr('teams.jr.quote', { title: tm.title || '' }) + ': ' + reasonText;
		var textVal = quotes ? quotes.ghep(quoteObj, wordList) : quoteObj + '\n\n' + wordList;
		if (modeVal === 'ask') {
			var keyName = stuckAgentName(tm),
				memberItem = keyName ? findMember(memberList, keyName) : null;
			return {
				mode: 'ask',
				path: '/messages',
				body: {
					text: textVal,
					as_job: false,
					client_msg_id: clientId,
					mentions:
						memberItem && (!memberItem.status || memberItem.status === 'active') ? [keyName] : [],
				},
			};
		}
		return {
			mode: 'answer',
			path: '/tasks/' + encodeURIComponent(tm.id) + '/answer',
			body: { answer: wordList, text: textVal, client_msg_id: clientId },
		};
	}

	function blockedCardMarkup(tm, viewObj) {
		viewObj = viewObj || {};
		var kindName = tm.block_kind || 'failed';
		var open = jobOpenSet(tm, viewObj, false);
		// Criteria may be edited on a stopped job as well; acceptance_failed re-checks without redoing the work.
		var isChecking = kindName === 'acceptance_review' || kindName === 'acceptance_checking';
		var canBeAnswered = canAnswer(tm);
		var isReplying = canBeAnswered && viewObj.reply && viewObj.reply.id === tm.id;
		return jobCardMarkup(tm.title, {
			cls: 'tm-jb-ask',
			lead: stateIconMarkup('ask'),
			titleAttr: 'data-view-task="' + escapeHtml(tm.id) + '"',
			icons:
				(isChecking
					? ''
					: jobIconMarkup(
							'clipboard-check',
							'data-acc-edit="' + escapeHtml(tm.id) + '"',
							tr('teams.acc.set'),
						)) +
				jobIconMarkup(
					'x',
					'data-cancel="' + escapeHtml(tm.id) + '"',
					tr('teams.jb.cancel'),
					'tm-jb-bad',
				),
			meta:
				(viewObj.leaderKey ? faceLabel(viewObj.members, viewObj.leaderKey) : '') +
				jobFoldMarkup(tm, open),
			below:
				'<div class="tm-jb-why">' +
				escapeHtml(tm.block_reason || tr(BLOCK_REASON_KEYS[kindName] || BLOCK_REASON_KEYS.failed)) +
				'</div><div class="tm-jb-go">' +
				(canBeAnswered ? jobReplyButtonMarkup(tm, isReplying) : '') +
				blockedButtonMarkup(tm) +
				'</div>' +
				(isReplying ? jobReplyMarkup(tm, viewObj.reply, viewObj.members) : '') +
				(open ? jobStepsMarkup(tm.steps, viewObj.members) : ''),
		});
	}

	function runningCardMarkup(tm, viewObj) {
		var open = jobOpenSet(tm, viewObj, true);
		return jobCardMarkup(tm.title, {
			cls: 'tm-jb-run',
			lead: stateIconMarkup('run'),
			titleAttr: 'data-view-task="' + escapeHtml(tm.id) + '"',
			icons:
				jobIconMarkup('pencil', 'data-amend="' + escapeHtml(tm.id) + '"', tr('teams.amend')) +
				jobIconMarkup(
					'clipboard-check',
					'data-acc-edit="' + escapeHtml(tm.id) + '"',
					tr('teams.acc.set'),
				) +
				jobIconMarkup(
					'square',
					'data-cancel="' + escapeHtml(tm.id) + '"',
					tr('teams.jb.cancel'),
					'tm-jb-bad',
				),
			meta:
				(viewObj.leaderKey ? faceLabel(viewObj.members, viewObj.leaderKey) : '') +
				jobFoldMarkup(tm, open) +
				metaGiven(tm),
			below: open ? jobStepsMarkup(tm.steps, viewObj.members) : '',
		});
	}

	function waitingCardMarkup(tm, position) {
		var starEl = tm.team_prio != null;
		var labelText = tr(starEl ? 'teams.unprioritize' : 'teams.prioritize');
		return jobCardMarkup(tm.title, {
			cls: 'tm-jb-wait',
			lead: '<span class="tm-jb-pos">' + position + '</span>',
			titleAttr: 'data-view-task="' + escapeHtml(tm.id) + '"',
			icons:
				jobIconMarkup(
					'clipboard-check',
					'data-acc-edit="' + escapeHtml(tm.id) + '"',
					tr('teams.acc.set'),
				) +
				jobIconMarkup(
					'x',
					'data-cancel="' + escapeHtml(tm.id) + '"',
					tr('teams.jb.cancel'),
					'tm-jb-bad',
				) +
				'<button type="button" class="tm-jb-ic tm-jb-star' +
				(starEl ? ' is-on' : '') +
				'" data-prio="' +
				escapeHtml(tm.id) +
				'" data-on="' +
				(starEl ? '0' : '1') +
				'" aria-pressed="' +
				(starEl ? 'true' : 'false') +
				'" aria-label="' +
				escapeHtml(labelText) +
				'" title="' +
				escapeHtml(labelText) +
				'">' +
				iconSvg('star') +
				'</button>',
			meta: metaGiven(tm),
		});
	}

	// Acceptance criteria, one per line: file: path | contains: path | min chars | phrase, phrase | json: path
	// | key, key | cmd: command | confirm: path
	function parseCriteria(textVal) {
		var result = [],
			invalid = [];
		String(textVal || '')
			.split('\n')
			.forEach(function (lineText) {
				var ln = lineText.trim();
				if (!ln) return;
				var idx = ln.indexOf(':');
				var key = idx > 0 ? ln.slice(0, idx).trim().toLowerCase() : '';
				var pieces = (idx > 0 ? ln.slice(idx + 1) : '').split('|').map(function (it) {
					return it.trim();
				});
				var listEl = function (it) {
					return String(it || '')
						.split(',')
						.map(function (yVal) {
							return yVal.trim();
						})
						.filter(Boolean);
				};
				if (key === 'file' && pieces[0]) result.push({ kind: 'file_exists', path: pieces[0] });
				else if (key === 'contains' && pieces[0])
					result.push({
						kind: 'file_contains',
						path: pieces[0],
						min_chars: Number(pieces[1]) || 0,
						must_contain: listEl(pieces[2]),
					});
				else if (key === 'json' && pieces[0])
					result.push({ kind: 'json_keys', path: pieces[0], keys: listEl(pieces[1]) });
				else if (key === 'cmd' && pieces[0])
					result.push({ kind: 'command_ok', command: ln.slice(idx + 1).trim() });
				else if (key === 'confirm-message')
					result.push({ kind: 'owner_confirm', target: 'message' });
				else if (key === 'confirm')
					result.push(
						pieces[0] ? { kind: 'owner_confirm', path: pieces[0] } : { kind: 'owner_confirm' },
					);
				else invalid.push(ln);
			});
		return { criteria: result, bad: invalid };
	}

	function acceptEditorMarkup(tm, viewObj) {
		if (!viewObj || viewObj.accEdit !== tm.id) return '';
		return (
			'<form class="tm-form tm-acc-form" data-acc-task="' +
			escapeHtml(tm.id) +
			'" onsubmit="return false">' +
			// for= ties the label to the textarea; otherwise the leading (i) button would become the label's control.
			'<label class="tm-field" for="tm-acc-' +
			escapeHtml(tm.id) +
			'"><span>' +
			escapeHtml(tr('teams.acc.criteria')) +
			infoButton() +
			'</span>' +
			'<textarea id="tm-acc-' +
			escapeHtml(tm.id) +
			'" name="tm-acc-text" rows="4"></textarea></label>' +
			infoBlock('<div class="tm-sub">' + escapeHtml(tr('teams.acc.help')) + '</div>') +
			'<div class="tm-sub">' +
			escapeHtml(tr('teams.acc.replace')) +
			'</div>' +
			'<label class="tm-field tm-cap"><span>' +
			escapeHtml(tr('teams.acc.rounds')) +
			'</span><input type="number" min="0" max="5" name="tm-acc-rounds" value="2"></label>' +
			'<div class="tm-actions"><button type="button" class="ws-btn tm-primary tm-acc-save">' +
			escapeHtml(tr('teams.save')) +
			'</button><button type="button" class="ws-btn" data-acc-edit="">' +
			escapeHtml(tr('teams.cancel')) +
			'</button></div></form>'
		);
	}

	// Owner acceptance card: what was checked, then Accept or Send back.
	var ACCEPT_VERDICT_KEYS = {
		pass: 'teams.acc.v.pass',
		fail: 'teams.acc.v.fail',
		unknown: 'teams.acc.v.unknown',
	};
	function acceptanceCardHtml(msg) {
		var item = (msg.meta || {}).acceptance || {};
		var rowList = (item.last || [])
			.map(function (it) {
				var ctr = (item.criteria || [])[it.idx] || {};
				var what = ctr.label || ctr.path || ctr.command || ctr.kind || '';
				var evt = it.evidence || {};
				return (
					'<li><b>' +
					escapeHtml(tr(ACCEPT_VERDICT_KEYS[it.verdict] || ACCEPT_VERDICT_KEYS.unknown)) +
					'</b> · ' +
					escapeHtml(what) +
					(evt.detail ? ' · ' + escapeHtml(evt.detail) : '') +
					(evt.sha256 ? ' <code>' + escapeHtml(String(evt.sha256).slice(0, 12)) + '</code>' : '') +
					'</li>'
				);
			})
			.join('');
		var isWaiting = item.status === 'review';
		return (
			'<div class="tm-ap tm-acc tm-ap-' +
			escapeHtml(item.status || '') +
			'" data-mid="' +
			escapeHtml(msg.id) +
			'" role="group"><div class="tm-ap-head">' +
			iconSvg('check') +
			'<b>' +
			escapeHtml(tr('teams.acc.title')) +
			'</b></div>' +
			'<ul class="tm-ap-calls">' +
			rowList +
			'</ul>' +
			((item.stale || []).length
				? '<div class="tm-note-line">' + escapeHtml(tr('teams.acc.stale')) + '</div>'
				: '') +
			(isWaiting
				? '<div class="tm-actions"><button type="button" class="ws-btn tm-primary" data-acc-decide="accept" data-acc="' +
					escapeHtml(item.task_id) +
					'" data-acc-rev="' +
					escapeHtml(item.revision) +
					'" data-acc-round="' +
					escapeHtml(item.rounds) +
					'" data-acc-contract="' +
					escapeHtml(item.contract_version || '') +
					'" data-acc-manifest="' +
					escapeHtml(item.output_manifest_hash || '') +
					'">' +
					escapeHtml(tr('teams.acc.accept')) +
					'</button><button type="button" class="ws-btn" data-acc-decide="reject" data-acc="' +
					escapeHtml(item.task_id) +
					'" data-acc-rev="' +
					escapeHtml(item.revision) +
					'" data-acc-round="' +
					escapeHtml(item.rounds) +
					'" data-acc-contract="' +
					escapeHtml(item.contract_version || '') +
					'" data-acc-manifest="' +
					escapeHtml(item.output_manifest_hash || '') +
					'">' +
					escapeHtml(tr('teams.acc.reject')) +
					'</button></div>'
				: '<div class="tm-ap-state">' +
					escapeHtml(
						tr(item.status === 'accepted' ? 'teams.acc.st.accepted' : 'teams.acc.st.closed'),
					) +
					'</div>') +
			'</div>'
		);
	}

	function acceptanceDecisionPayload(dataAttrs, decisionMeta, noteEl) {
		var bodyEl = {
			decision: decisionMeta,
			note: noteEl || '',
			revision: Number(dataAttrs.accRev) || null,
			round: Number(dataAttrs.accRound) || null,
			contract_version: Number(dataAttrs.accContract) || null,
			output_manifest_hash: dataAttrs.accManifest || '',
		};
		var sig = JSON.stringify(bodyEl);
		if (!dataAttrs.accDecisionKey || dataAttrs.accDecisionBody !== sig) {
			dataAttrs.accDecisionKey = newClientId();
			dataAttrs.accDecisionBody = sig;
		}
		bodyEl.decision_key = dataAttrs.accDecisionKey;
		return bodyEl;
	}

	function qualityPolicyPayload(inputEl) {
		var modeVal = inputEl.limit_migration || '';
		var valueText = inputEl.reference_usd;
		var isEmpty = valueText === '' || valueText === null || valueText === undefined;
		var qty = isEmpty ? null : Number(valueText);
		if (
			(inputEl.enabled && modeVal !== 'observe' && modeVal !== 'retain') ||
			typeof valueText === 'boolean' ||
			(!isEmpty && (!Number.isFinite(qty) || qty < 0))
		)
			return { ok: false };
		var bodyEl = { enabled: !!inputEl.enabled, reference_usd: qty };
		if (modeVal) bodyEl.limit_migration = modeVal;
		return { ok: true, body: bodyEl };
	}

	function qualityTemplatePayload(templateObj, versionText, criteriaList) {
		templateObj = templateObj || {};
		return {
			expected_version: Number(versionText),
			criteria: criteriaList,
			expected_outputs: templateObj.expected_outputs || [],
			source_refs: templateObj.source_refs || [],
			fix_rounds: templateObj.fix_rounds === undefined ? 2 : templateObj.fix_rounds,
		};
	}

	function qualityPolicyHtml(teamObj) {
		var part = teamObj.quality_policy || {};
		var templateObj = teamObj.acceptance_template;
		var lineList = templateObj
			? (templateObj.criteria || [])
					.map(function (ctr) {
						if (ctr.kind === 'owner_confirm')
							return ctr.target === 'message' ? 'confirm-message:' : 'confirm: ' + (ctr.path || '');
						if (ctr.kind === 'file_exists') return 'file: ' + ctr.path;
						if (ctr.kind === 'file_contains')
							return (
								'contains: ' +
								ctr.path +
								' | ' +
								(ctr.min_chars || 0) +
								' | ' +
								(ctr.must_contain || []).join(', ')
							);
						if (ctr.kind === 'json_keys')
							return 'json: ' + ctr.path + ' | ' + (ctr.keys || []).join(', ');
						if (ctr.kind === 'command_ok') return 'cmd: ' + ctr.command;
						return '';
					})
					.join('\n')
			: 'confirm-message:';
		return (
			'<section class="tm-sec"><div class="tm-qhead">' +
			escapeHtml(tr('teams.quality.title')) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.quality.explain'))) +
			'<form class="tm-form tm-quality-form" onsubmit="return false"><label class="tm-radio"><input type="checkbox" class="tm-quality-enabled"' +
			(part.enabled ? ' checked' : '') +
			'><span>' +
			escapeHtml(tr('teams.quality.enable')) +
			'</span></label>' +
			'<label class="tm-field"><span>' +
			escapeHtml(tr('teams.quality.limit_choice')) +
			'</span><select class="tm-quality-migration">' +
			[
				['', 'teams.quality.choose'],
				['observe', 'teams.quality.observe'],
				['retain', 'teams.quality.retain'],
			]
				.map(function (resp) {
					var isSelected = part.limit_migration_selected ? part.limit_migration : '';
					return (
						'<option value="' +
						resp[0] +
						'"' +
						(isSelected === resp[0] ? ' selected' : '') +
						'>' +
						escapeHtml(tr(resp[1])) +
						'</option>'
					);
				})
				.join('') +
			'</select></label>' +
			'<label class="tm-field"><span>' +
			escapeHtml(tr('teams.quality.reference')) +
			'</span><input class="tm-quality-reference" type="number" min="0" step="any" value="' +
			escapeHtml(part.reference_usd == null ? '' : part.reference_usd) +
			'"></label><button type="button" class="ws-btn tm-quality-save">' +
			escapeHtml(tr('teams.save')) +
			'</button></form>' +
			'<details><summary>' +
			escapeHtml(tr('teams.quality.template')) +
			'</summary><form class="tm-form tm-template-form" data-template-version="' +
			escapeHtml(templateObj ? templateObj.version : 0) +
			'" onsubmit="return false"><label class="tm-field"><span>' +
			escapeHtml(tr('teams.quality.criteria')) +
			infoButton() +
			'</span>' +
			infoBlock(escapeHtml(tr('teams.acc.help'))) +
			'<textarea class="tm-template-criteria" rows="5">' +
			escapeHtml(lineList) +
			'</textarea></label><button type="button" class="ws-btn tm-template-save">' +
			escapeHtml(tr('teams.save')) +
			'</button></form></details></section>'
		);
	}

	function qualityUsageHtml(unreadObj, refText) {
		if (!unreadObj) return '';
		var moneyVal = unreadObj.money || {},
			covered = unreadObj.coverage || {};
		var knownSet = function (val) {
			return val !== null && val !== undefined && Number.isFinite(Number(val));
		};
		var readValue = function (val) {
			return knownSet(val) ? escapeHtml(val) : escapeHtml(tr('teams.quality.unknown'));
		};
		var rowList = [
			['teams.quality.reported', moneyVal.reported_usd],
			['teams.quality.estimated', moneyVal.estimated_usd],
			['teams.quality.subscription', moneyVal.subscription_equivalent_usd],
		];
		var markup =
			'<section class="tm-sec"><div class="tm-qhead">' +
			escapeHtml(tr('teams.quality.usage')) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.quality.usage_explain'))) +
			'<div>' +
			escapeHtml(tr('teams.quality.attempts')) +
			': ' +
			readValue(unreadObj.attempts) +
			' · ' +
			escapeHtml(tr('teams.quality.requests')) +
			': ' +
			readValue(unreadObj.requests) +
			'</div>' +
			'<div>' +
			escapeHtml(tr('teams.quality.tokens')) +
			': ' +
			readValue(unreadObj.tokens_in) +
			' / ' +
			readValue(unreadObj.tokens_out) +
			'</div>';
		rowList.forEach(function (resp) {
			markup +=
				'<div>' +
				escapeHtml(tr(resp[0])) +
				': ' +
				(knownSet(resp[1]) ? escapeHtml(Number(resp[1]).toFixed(4)) + ' USD' : readValue(null)) +
				'</div>';
		});
		if (covered.status !== 'observed')
			markup += '<div class="tm-note-line">' + escapeHtml(tr('teams.quality.partial')) + '</div>';
		var measuredW =
			(knownSet(moneyVal.reported_usd) ? Number(moneyVal.reported_usd) : 0) +
			(knownSet(moneyVal.estimated_usd) ? Number(moneyVal.estimated_usd) : 0);
		if (knownSet(refText) && measuredW > Number(refText))
			markup +=
				'<div class="tm-note-line">' + escapeHtml(tr('teams.quality.above_reference')) + '</div>';
		var roleList = unreadObj.roles || {};
		if (Object.keys(roleList).length)
			markup +=
				'<details><summary>' +
				escapeHtml(tr('teams.quality.roles')) +
				'</summary>' +
				Object.keys(roleList)
					.map(function (roleName) {
						var resp = roleList[roleName];
						return (
							'<div>' +
							escapeHtml(tr(TURN_ROLE_KEYS[roleName] || 'teams.quality.shared')) +
							': ' +
							readValue(resp.attempts) +
							' · ' +
							readValue(resp.tokens_in) +
							' / ' +
							readValue(resp.tokens_out) +
							'</div>'
						);
					})
					.join('') +
				'</details>';
		return markup + '</section>';
	}

	function taskQualityHtml(detailText) {
		if (!detailText) return '';
		var acceptInfo = detailText.acceptance || {};
		var isStale =
			(acceptInfo.status === 'passed' || acceptInfo.status === 'accepted') &&
			acceptInfo.completion_valid === false;
		var notVerified =
			detailText.task &&
			detailText.task.status === 'done' &&
			(!detailText.acceptance || acceptInfo.verification === 'legacy_unverified');
		return (
			'<details class="tm-task-quality"><summary>' +
			escapeHtml(tr('teams.quality.task_usage')) +
			'</summary>' +
			(notVerified
				? '<div class="tm-note-line">' + escapeHtml(tr('teams.quality.unverified')) + '</div>'
				: '') +
			(isStale
				? '<div class="tm-note-line">' + escapeHtml(tr('teams.quality.stale')) + '</div>'
				: '') +
			qualityUsageHtml(detailText.usage) +
			'</details>'
		);
	}

	// Job strip: one pill above the composer, styled like the main chat's background-work pill; pressing it
	// shows details. Amber when a job waits on the owner, green while jobs run. A waiting job drops out of the
	// pill once the owner has written in the chat after it stopped (it stays in the Jobs tab and header chip
	// until resolved). Handing over a new job does not count as that answer.
	function ownerSaidAt(msgList) {
		var atPos = 0;
		(msgList || []).forEach(function (msg) {
			if (!msg || msg.author_kind !== 'owner' || (msg.meta && msg.meta.as_job)) return;
			var tsVal = Number(msg.ts) || 0;
			if (tsVal > 1e12) tsVal = tsVal / 1000;
			if (tsVal > atPos) atPos = tsVal;
		});
		return atPos;
	}

	// Messages calling the owner that are still unread, oldest first. `askList` holds [{id, ts}] of flagged
	// messages; one stops waiting once the owner wrote after it (ownerTime) or it was seen on screen (seenMap).
	function atPending(askList, ownerTime, seenMap) {
		return (askList || [])
			.filter(function (item) {
				var tsVal = Number(item && item.ts) || 0;
				if (tsVal > 1e12) tsVal = tsVal / 1000;
				return item && !(seenMap || {})[item.id] && !(ownerTime && tsVal <= ownerTime);
			})
			.map(function (item) {
				return Number(item.id);
			})
			.sort(function (it, yVal) {
				return it - yVal;
			});
	}
	// Floating jump button at the top of the chat: an up arrow with "@" and the waiting count.
	function atJumpHtml(cnt) {
		return cnt
			? iconSvg('chevrons-up') +
					'<span class="notification-badge tm-at-n">@' +
					(cnt > 99 ? '99+' : cnt) +
					'</span>'
			: '';
	}

	function stripState(qv, seenTime) {
		qv = qv || {};
		var askList = (qv.blocked || []).filter(function (tm) {
			return !(seenTime && Number(tm.updated_at || 0) <= seenTime);
		});
		var runList = qv.running || [];
		return {
			asks: askList,
			runs: runList,
			tone: askList.length ? 'ask' : runList.length ? 'run' : '',
		};
	}

	function askRowMarkup(tm) {
		var kindName = tm.block_kind || 'failed';
		return (
			'<li class="bg-row tm-sr tm-sr-ask"><div class="tm-sr-head">' +
			stateIconMarkup('ask') +
			'<button type="button" class="tm-sr-title" data-view-task="' +
			escapeHtml(tm.id) +
			'">' +
			escapeHtml(tm.title) +
			'</button>' +
			jobIconMarkup(
				'x',
				'data-cancel="' + escapeHtml(tm.id) + '"',
				tr('teams.jb.cancel'),
				'tm-jb-bad',
			) +
			'</div>' +
			'<div class="tm-sr-why">' +
			escapeHtml(tm.block_reason || tr(BLOCK_REASON_KEYS[kindName] || BLOCK_REASON_KEYS.failed)) +
			'</div>' +
			'<div class="tm-sr-go">' +
			(canAnswer(tm) ? jobReplyButtonMarkup(tm, false) : '') +
			blockedButtonMarkup(tm) +
			'</div></li>'
		);
	}

	function runRowMarkup(tm, memberList) {
		var stepList = tm.steps || [];
		var nowMs = stepList.filter(function (it) {
			return it.status === 'running';
		});
		var isDone = stepList.filter(function (it) {
			return it.status === 'done';
		}).length;
		return (
			'<li class="bg-row tm-sr"><div class="tm-sr-head">' +
			stateIconMarkup('run') +
			'<button type="button" class="tm-sr-title" data-view-task="' +
			escapeHtml(tm.id) +
			'">' +
			escapeHtml(tm.title) +
			'</button>' +
			jobIconMarkup('pencil', 'data-amend="' + escapeHtml(tm.id) + '"', tr('teams.amend')) +
			jobIconMarkup(
				'square',
				'data-cancel="' + escapeHtml(tm.id) + '"',
				tr('teams.jb.cancel'),
				'tm-jb-bad',
			) +
			'</div>' +
			(nowMs.length || stepList.length
				? '<div class="tm-sr-meta">' +
					nowMs
						.slice(0, 3)
						.map(function (it) {
							return faceLabel(memberList, it.agent_key);
						})
						.join('') +
					(stepList.length
						? '<span class="tm-jb-m">' +
							iconSvg('list-checks') +
							isDone +
							'/' +
							stepList.length +
							'</span>'
						: '') +
					'</div>'
				: '') +
			'</li>'
		);
	}

	// Pill plus details. options.seenAt: last owner message time (seconds); options.open: details expanded.
	function jobStripHtml(qv, memberList, options) {
		options = options || {};
		var str = stripState(qv, options.seenAt);
		if (!str.tone) return '';
		var firstEl = str.tone === 'ask' ? str.asks[0] : str.runs[0];
		var hasMore = str.asks.length + str.runs.length - 1;
		var textVal =
			str.tone === 'ask' ? tr('teams.strip.ask', { title: firstEl.title }) : firstEl.title;
		var headEl = [];
		if (str.asks.length) headEl.push(tr('teams.strip.head_ask', { n: str.asks.length }));
		if (str.runs.length) headEl.push(tr('teams.strip.head_run', { n: str.runs.length }));
		var open = !!options.open;
		return (
			'<button type="button" class="bg-pill" data-strip="1" aria-haspopup="dialog" aria-controls="tm-strip-pop" aria-expanded="' +
			(open ? 'true' : 'false') +
			'" title="' +
			escapeHtml(headEl.join(' · ') + ' · ' + tr('bgs.pill_hint')) +
			'">' +
			'<span class="bg-dot" aria-hidden="true"></span><span class="bg-pill-txt">' +
			escapeHtml(textVal) +
			'</span>' +
			(hasMore > 0 ? '<span class="bg-pill-more">+' + hasMore + '</span>' : '') +
			'<span class="bg-caret" aria-hidden="true"></span></button>' +
			'<div class="bg-pop" id="tm-strip-pop" role="dialog" aria-label="' +
			escapeHtml(headEl.join(' · ')) +
			'"' +
			(open ? '' : ' hidden') +
			'>' +
			'<div class="bg-pop-head"><span class="bg-dot" aria-hidden="true"></span><span>' +
			escapeHtml(headEl.join(' · ')) +
			'</span></div>' +
			'<ul class="bg-list">' +
			str.asks.map(askRowMarkup).join('') +
			str.runs
				.slice(0, 3)
				.map(function (tm) {
					return runRowMarkup(tm, memberList);
				})
				.join('') +
			'</ul>' +
			'<button type="button" class="bg-open" data-open-jobs="1">' +
			escapeHtml(tr('teams.strip.open')) +
			'</button></div>'
		);
	}

	// Initial side tab: Jobs when there is anything above the archive (running, waiting, queued, finished),
	// otherwise Info. `tally` comes from the list row and is used before the queue loads.
	function defaultTab(queueList, tally) {
		var qv = queueList || {};
		var cnt =
			(qv.running || []).length +
			(qv.blocked || []).length +
			(qv.waiting || []).length +
			(qv.finished || []).length;
		if (!queueList && tally)
			cnt =
				(Number(tally.running) || 0) + (Number(tally.blocked) || 0) + (Number(tally.waiting) || 0);
		return cnt ? 'jobs' : 'info';
	}

	// Side panel tabs with icon and word; Jobs also shows the open job count.
	var TAB_ICONS = { info: 'info', jobs: 'list-checks', team: 'users' };
	function sideTabsHtml(tabName, queueList) {
		queueList = queueList || {};
		var open =
			(queueList.running || []).length +
			(queueList.blocked || []).length +
			(queueList.waiting || []).length;
		// owner's chosen order: Jobs, Info, Team
		return ['jobs', 'info', 'team']
			.map(function (key) {
				return (
					'<button type="button" class="tm-tab" role="tab" data-tab="' +
					key +
					'" aria-selected="' +
					(tabName === key ? 'true' : 'false') +
					'">' +
					iconSvg(TAB_ICONS[key]) +
					'<span>' +
					escapeHtml(tr(TAB_LABEL_KEYS[key])) +
					'</span>' +
					(key === 'jobs' && open ? '<span class="tm-tab-n">' + open + '</span>' : '') +
					'</button>'
				);
			})
			.join('');
	}

	function groupHeader(keyName, cnt, extraInfo) {
		return (
			'<div class="tm-qhead tm-jb-h' +
			(extraInfo ? ' ' + extraInfo : '') +
			'">' +
			escapeHtml(tr(keyName)) +
			' <span class="tm-qn">' +
			cnt +
			'</span></div>'
		);
	}

	// Jobs tab: Waiting for you first, then Running, Up next in run order, then finished jobs and the Archive.
	function queueHtml(qv, viewObj) {
		qv = qv || {};
		viewObj = viewObj || {};
		var isRunning = qv.running || [],
			isWaiting = qv.waiting || [],
			isBlocked = qv.blocked || [];
		var finishedAt = finishedMarkup(qv.finished || [], qv.archived || [], viewObj);
		if (!isRunning.length && !isWaiting.length && !isBlocked.length) {
			return (
				(finishedAt
					? ''
					: '<div class="tm-empty">' + escapeHtml(tr('teams.queue_empty')) + '</div>') + finishedAt
			);
		}
		var markup = '';
		if (isBlocked.length) {
			markup += groupHeader('teams.queue_blocked', isBlocked.length, 'tm-jb-h-ask');
			markup += isBlocked
				.map(function (tm) {
					return blockedCardMarkup(tm, viewObj) + acceptEditorMarkup(tm, viewObj);
				})
				.join('');
		}
		if (isRunning.length) {
			markup += groupHeader('teams.queue_running', isRunning.length);
			markup += isRunning
				.map(function (tm) {
					return runningCardMarkup(tm, viewObj) + acceptEditorMarkup(tm, viewObj);
				})
				.join('');
		}
		if (isWaiting.length) {
			markup += groupHeader('teams.queue_waiting', isWaiting.length);
			markup += isWaiting
				.map(function (tm, idx) {
					return waitingCardMarkup(tm, idx + 1) + acceptEditorMarkup(tm, viewObj);
				})
				.join('');
		}
		return markup + finishedAt;
	}

	// Five jobs per page for the narrow panel; the pager sits in the group title so it stays put when a card
	// opens.
	function clampPageNo(pageEl, totalVal) {
		var pageCount = Math.max(1, Math.ceil(totalVal / JOB_PAGE_SIZE));
		return Math.min(Math.max(0, Number(pageEl) || 0), pageCount - 1);
	}

	// `perPage`: 20 for file and link archives, 5 for jobs.
	function pagerMarkup(keyName, pageEl, totalVal, perPage) {
		var pageCount = Math.ceil(totalVal / (perPage || JOB_PAGE_SIZE));
		if (pageCount < 2) return '';
		var arrowMark = function (iconName, labelText, folder, isOff) {
			return (
				'<button type="button" class="tm-jb-ic" data-job-page="' +
				keyName +
				'" data-dir="' +
				folder +
				'" aria-label="' +
				escapeHtml(labelText) +
				'" title="' +
				escapeHtml(labelText) +
				'"' +
				(isOff ? ' disabled' : '') +
				'>' +
				iconSvg(iconName) +
				'</button>'
			);
		};
		return (
			'<span class="tm-jb-pg">' +
			arrowMark('chevron-left', tr('teams.jb.prev'), -1, pageEl <= 0) +
			'<span class="tm-jb-pgn">' +
			(pageEl + 1) +
			'/' +
			pageCount +
			'</span>' +
			arrowMark('chevron-right', tr('teams.jb.next'), 1, pageEl >= pageCount - 1) +
			'</span>'
		);
	}

	function jobsFiltered(listEl, queryText) {
		var wanted = foldName(queryText || '').trim();
		if (!wanted) return listEl;
		return listEl.filter(function (jobRec) {
			return foldName(jobRec.title).indexOf(wanted) >= 0;
		});
	}

	// Finished jobs stay until moved to the Archive; deletion only happens there (one or all). Clicking a
	// finished job shows what was done; long archives get a search box and a separate Delete all.
	function doneCardMarkup(jobRec, viewObj, archivedList) {
		var open = viewObj.openFin === jobRec.id;
		var keyList = archivedList ? jobRec.agents || [] : [];
		if (!archivedList)
			(jobRec.steps || []).forEach(function (stateObj) {
				if (stateObj.agent_key && keyList.indexOf(stateObj.agent_key) < 0)
					keyList.push(stateObj.agent_key);
			});
		var toggleFn =
			'data-fin-open="' +
			escapeHtml(jobRec.id) +
			'" aria-expanded="' +
			(open ? 'true' : 'false') +
			'"';
		var labelText = tr(open ? 'teams.fin_close' : 'teams.fin_open');
		return jobCardMarkup(jobRec.title, {
			cls:
				'tm-jb-done' +
				(archivedList ? ' tm-jb-arch' : '') +
				(jobRec.cancelled ? ' is-cancelled' : '') +
				(open ? ' is-open' : ''),
			lead: stateIconMarkup(jobRec.cancelled ? 'off' : 'done'),
			titleAttr: toggleFn,
			icons:
				(open && jobRec.task_id
					? jobIconMarkup(
							'message-circle',
							'data-view-task="' + escapeHtml(jobRec.task_id) + '"',
							tr('teams.view_msgs'),
						)
					: '') +
				(archivedList
					? jobIconMarkup(
							'undo-2',
							'data-job-unarchive="' + escapeHtml(jobRec.id) + '"',
							tr('teams.archive_back'),
						) +
						jobIconMarkup(
							'trash-2',
							'data-job-delete="' + escapeHtml(jobRec.id) + '"',
							tr('teams.archive_delete'),
							'tm-jb-bad',
						)
					: jobIconMarkup(
							'archive',
							'data-job-archive="' + escapeHtml(jobRec.id) + '"',
							tr('teams.jb.archive'),
						)),
			meta:
				keyList
					.slice(0, 3)
					.map(function (key) {
						return faceLabel(viewObj.members, key);
					})
					.join('') +
				(jobRec.updated_at
					? '<span class="tm-jb-m">' +
						iconSvg('clock') +
						escapeHtml(shortTime(jobRec.updated_at)) +
						'</span>'
					: '') +
				(jobRec.cancelled
					? '<span class="tm-jb-m">' + escapeHtml(tr('teams.jb.cancelled')) + '</span>'
					: '') +
				'<button type="button" class="tm-jb-fold" ' +
				toggleFn +
				' aria-label="' +
				escapeHtml(labelText) +
				'" title="' +
				escapeHtml(labelText) +
				'">' +
				iconSvg(open ? 'chevron-up' : 'chevron-down') +
				'</button>',
			below: open ? reportMarkup(jobRec, viewObj) : '',
		});
	}

	function archiveListMarkup(listEl, pageEl, viewObj) {
		if (!listEl.length)
			return '<div class="tm-jb-note">' + escapeHtml(tr('teams.jb.no_match')) + '</div>';
		return listEl
			.slice(pageEl * JOB_PAGE_SIZE, pageEl * JOB_PAGE_SIZE + JOB_PAGE_SIZE)
			.map(function (jobRec) {
				return doneCardMarkup(jobRec, viewObj, true);
			})
			.join('');
	}

	function finishedMarkup(finishedAt, archivedRows, viewObj) {
		var markup = '';
		if (finishedAt.length) {
			var filePath = clampPageNo(viewObj.finPage, finishedAt.length);
			markup +=
				'<div class="tm-qhead tm-qhead-done tm-jb-h">' +
				escapeHtml(tr('teams.queue_finished')) +
				' <span class="tm-qn">' +
				finishedAt.length +
				'</span>' +
				pagerMarkup('fin', filePath, finishedAt.length) +
				'</div>';
			markup += finishedAt
				.slice(filePath * JOB_PAGE_SIZE, filePath * JOB_PAGE_SIZE + JOB_PAGE_SIZE)
				.map(function (jobRec) {
					return doneCardMarkup(jobRec, viewObj, false);
				})
				.join('');
		}
		if (archivedRows.length) {
			var apIsOpen = !!viewObj.archOpen;
			var listEl = jobsFiltered(archivedRows, viewObj.archQuery);
			var approval = clampPageNo(viewObj.archPage, listEl.length);
			markup +=
				'<div class="tm-qhead tm-qhead-arch tm-jb-h"><button type="button" class="tm-arch-toggle" aria-expanded="' +
				(apIsOpen ? 'true' : 'false') +
				'">' +
				escapeHtml(tr('teams.archive')) +
				' <span class="tm-qn">' +
				archivedRows.length +
				'</span>' +
				iconSvg(apIsOpen ? 'chevron-down' : 'chevron-right') +
				'</button>' +
				(apIsOpen ? pagerMarkup('arch', approval, listEl.length) : '') +
				'</div>';
			if (apIsOpen) {
				if (archivedRows.length > JOB_PAGE_SIZE) {
					markup +=
						'<label class="tm-jb-search">' +
						iconSvg('search') +
						'<input type="search" class="tm-jb-q" value="' +
						escapeHtml(viewObj.archQuery || '') +
						'" placeholder="' +
						escapeHtml(tr('teams.jb.search')) +
						'" aria-label="' +
						escapeHtml(tr('teams.jb.search')) +
						'" enterkeyhint="search"></label>';
				}
				markup +=
					'<div class="tm-jb-archive">' + archiveListMarkup(listEl, approval, viewObj) + '</div>';
				markup +=
					'<div class="tm-jb-danger"><button type="button" class="tm-jb-delall" data-job-delete-all="1">' +
					iconSvg('trash-2') +
					escapeHtml(tr('teams.archive_clear')) +
					'</button></div>';
			}
		}
		return markup;
	}

	// Report of a finished job: end time and duration, the leader's result (first lines, expandable), then one
	// line per step. Archived jobs are listed light, so the report loads on open (viewObj.details, keyed by
	// task id).
	function reportMarkup(jobRec, viewObj) {
		var data = jobRec.result !== undefined ? jobRec : (viewObj.details || {})[jobRec.task_id];
		if (data === 'error')
			return (
				'<div class="tm-report"><div class="tm-jb-note">' +
				escapeHtml(tr('teams.jb.load_err')) +
				'</div></div>'
			);
		if (!data || data === 'loading')
			return (
				'<div class="tm-report"><div class="tm-jb-note">' +
				escapeHtml(tr('teams.jb.loading')) +
				'</div></div>'
			);
		var mandate = typeof window !== 'undefined' && window.mdToHtml;
		var result0 = String(data.result || '').trim();
		var resultMarkup = result0
			? mandate
				? (function () {
						try {
							return (
								'<div class="msg-naota tm-mdwrap"><div class="bubble">' +
								mandate(result0, currentBrain()) +
								'</div></div>'
							);
						} catch (ev) {
							return escapeHtml(result0);
						}
					})()
				: escapeHtml(result0).replace(/\n/g, '<br>')
			: '<p class="tm-sub">' + escapeHtml(tr('teams.fin_no_result')) + '</p>';
		var hasEnded = data.updated_at || jobRec.updated_at;
		var whenVal = hasEnded ? endedAtText(hasEnded) : '';
		var tookMs =
			data.created_at && hasEnded
				? Math.max(1, Math.round((Number(hasEnded) - Number(data.created_at)) / 60))
				: 0;
		var isLong = result0.length > 280 || result0.split('\n').length > 4;
		var isFull = !!(viewObj.fullReport || {})[jobRec.id];
		var stepList = data.steps || [];
		return (
			'<div class="tm-report">' +
			'<div class="tm-report-meta"><span class="tm-jb-m">' +
			iconSvg(jobRec.cancelled ? 'circle-x' : 'circle-check') +
			escapeHtml(
				tr(jobRec.cancelled ? 'teams.fin_cancelled_at' : 'teams.fin_done_at', { when: whenVal }),
			) +
			'</span>' +
			(tookMs
				? '<span class="tm-jb-m">' +
					iconSvg('hourglass') +
					escapeHtml(tr('teams.jb.took', { n: tookMs })) +
					'</span>'
				: '') +
			'</div>' +
			'<div class="tm-jb-sub">' +
			escapeHtml(tr('teams.jb.result')) +
			'</div>' +
			'<div class="tm-report-body' +
			(isLong && !isFull ? ' is-clamped' : '') +
			'">' +
			resultMarkup +
			'</div>' +
			(isLong
				? '<button type="button" class="tm-jb-more" data-rep-more="' +
					escapeHtml(jobRec.id) +
					'" aria-expanded="' +
					(isFull ? 'true' : 'false') +
					'">' +
					escapeHtml(tr(isFull ? 'teams.fin_close' : 'teams.jb.more')) +
					iconSvg(isFull ? 'chevron-up' : 'chevron-right') +
					'</button>'
				: '') +
			(stepList.length
				? '<div class="tm-jb-sub">' +
					escapeHtml(tr('teams.jb.who')) +
					'</div>' +
					jobStepsMarkup(stepList, viewObj.members || [], 'done')
				: '') +
			'</div>'
		);
	}

	// ---- composer ---- Accent-insensitive, case-insensitive NFC fold so "lan" finds "Lân" whichever way it
	// was typed. "đ" is not a combining mark.
	function foldName(str) {
		str = String(str == null ? '' : str);
		if (str.normalize) str = str.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		return str
			.replace(/\u0111/g, 'd')
			.replace(/\u0110/g, 'D')
			.toLowerCase();
	}

	// @ suggestions: accent-insensitive match on the start of any word in the name, slug or role; already
	// picked members are left out.
	function mentionMatches(memberList, queryText, pickedOne) {
		var qv = foldName(queryText).trim();
		var startList = function (str) {
			str = foldName(str);
			if (!qv) return true;
			if (str.indexOf(qv) === 0) return true;
			return (
				str.split(/[^\p{L}\p{N}]+/u).some(function (widthVal) {
					return widthVal && widthVal.indexOf(qv) === 0;
				}) || str.indexOf(' ' + qv) >= 0
			);
		};
		return (memberList || [])
			.filter(function (msg) {
				if (msg.status && msg.status !== 'active') return false;
				if ((pickedOne || []).indexOf(msg.agent_key) >= 0) return false;
				return startList(msg.name) || startList(msg.slug) || (qv && startList(msg.title));
			})
			.slice(0, 8);
	}

	// Mentions are the "@Name" / "@slug" tokens still in the text, in order. The "@" must start the text or
	// follow a non-alphanumeric character (so "ho@lan.vn" calls nobody) and the name must end at a word
	// boundary. Matching runs on NFC text. When two names start at the same spot the longer wins. Identity
	// follows agent_key: a suggestion pick stores {key, label}, and while its "@label" token is intact it calls
	// exactly that key, even if two assistants share a name. Editing the token drops the pick. A typed name
	// that matches one member still calls; a typed name shared by several calls nobody and reports `ambiguous`.
	var EVERYONE_TOKEN = 'all';
	function mentionScan(textVal, memberList, pickedSet) {
		var normalize = function (str) {
			str = String(str || '');
			return (str.normalize ? str.normalize('NFC') : str).toLowerCase();
		};
		var lowered = normalize(textVal);
		var wordRx = /[\p{L}\p{M}\p{N}_]/u;
		var posIndex = {};
		var isActive = {};
		var clampedVal = function (idx, lengthVal) {
			var previous = idx ? lowered.charAt(idx - 1) : '';
			var nextVal = lowered.charAt(idx + 1 + lengthVal);
			return (!previous || !wordRx.test(previous)) && (!nextVal || !wordRx.test(nextVal));
		};
		(memberList || []).forEach(function (msg) {
			if (msg.status && msg.status !== 'active') return;
			isActive[msg.agent_key] = true;
			[msg.name, msg.slug].forEach(function (cnt) {
				var labelText = String(cnt || '').trim();
				cnt = normalize(cnt).trim();
				if (!cnt) return;
				var atPos = 0,
					idx;
				while ((idx = lowered.indexOf('@' + cnt, atPos)) >= 0) {
					if (clampedVal(idx, cnt.length)) {
						var grp = posIndex[idx];
						if (!grp || cnt.length > grp.len)
							posIndex[idx] = { i: idx, len: cnt.length, keys: [msg.agent_key], label: labelText };
						else if (cnt.length === grp.len && grp.keys.indexOf(msg.agent_key) < 0)
							grp.keys.push(msg.agent_key);
					}
					atPos = idx + 1;
				}
			});
		});
		// A pick beats any name-based reading at the token it owns (one spot per pick).
		var isClaimed = {};
		var legacyVal = [];
		// Newest pick first: picking "Lan", deleting it and picking "Lan Anh" leaves the old pick without a token
		// of its own.
		(pickedSet || []).forEach(function (part) {
			if (part && typeof part !== 'object') legacyVal.push(part);
		});
		(pickedSet || [])
			.slice()
			.reverse()
			.forEach(function (part) {
				if (!part || typeof part !== 'object') return;
				if (!isActive[part.key]) return;
				var cnt = normalize(part.label).trim();
				if (!cnt) return;
				var atPos = 0,
					idx;
				while ((idx = lowered.indexOf('@' + cnt, atPos)) >= 0) {
					if (!isClaimed[idx] && clampedVal(idx, cnt.length)) {
						isClaimed[idx] = true;
						posIndex[idx] = {
							i: idx,
							len: cnt.length,
							keys: [part.key],
							label: String(part.label),
							picked: true,
						};
						// A shorter name starting at the same spot (e.g. "@Lan" inside "@Lan Anh") no longer counts.
						return;
					}
					atPos = idx + 1;
				}
			});
		// @all calls every active member.
		var everything = false,
			indexA = 0,
			jobIdx;
		while ((jobIdx = lowered.indexOf('@' + EVERYONE_TOKEN, indexA)) >= 0) {
			if (clampedVal(jobIdx, EVERYONE_TOKEN.length)) {
				everything = true;
				break;
			}
			indexA = jobIdx + 1;
		}
		var usedSet = {},
			result = [],
			isAmbiguous = [];
		Object.keys(posIndex)
			.map(Number)
			.sort(function (item, other) {
				return item - other;
			})
			.forEach(function (idx) {
				var grp = posIndex[idx],
					keyName = null;
				if (grp.keys.length === 1) keyName = grp.keys[0];
				else {
					legacyVal.some(function (key) {
						if (!usedSet[key] && grp.keys.indexOf(key) >= 0) {
							keyName = key;
							return true;
						}
						return false;
					});
					if (!keyName && isAmbiguous.indexOf(grp.label) < 0) isAmbiguous.push(grp.label);
				}
				if (keyName) {
					usedSet[keyName] = true;
					if (result.indexOf(keyName) < 0) result.push(keyName);
				}
			});
		if (everything) {
			(memberList || []).forEach(function (msg) {
				if ((!msg.status || msg.status === 'active') && result.indexOf(msg.agent_key) < 0)
					result.push(msg.agent_key);
			});
		}
		return { keys: result, ambiguous: isAmbiguous, all: everything };
	}

	// Removes one member from the draft: deletes their "@name" token (picked tokens first, then typed ones) and
	// the matching pick. Returns the new {text, picked}.
	function removeMention(textVal, memberList, pickedSet, keyName) {
		var normalize = function (str) {
			str = String(str || '');
			return str.normalize ? str.normalize('NFC') : str;
		};
		var tm = normalize(textVal);
		var lowered = tm.toLowerCase();
		var wordRx = /[\p{L}\p{M}\p{N}_]/u;
		var isMine = [],
			otherList = [];
		(pickedSet || []).forEach(function (part) {
			if (part && typeof part === 'object')
				(part.key === keyName ? isMine : otherList).push(normalize(part.label).toLowerCase());
		});
		(memberList || []).forEach(function (msg) {
			if (msg.status && msg.status !== 'active') return;
			[msg.name, msg.slug].forEach(function (cnt) {
				cnt = normalize(cnt).trim().toLowerCase();
				if (cnt) (msg.agent_key === keyName ? isMine : otherList).push(cnt);
			});
		});
		var atPos = function (idx, cnt) {
			if (lowered.substr(idx + 1, cnt.length) !== cnt) return false;
			var previous = idx ? lowered.charAt(idx - 1) : '',
				nextVal = lowered.charAt(idx + 1 + cnt.length);
			return (!previous || !wordRx.test(previous)) && (!nextVal || !wordRx.test(nextVal));
		};
		// Cut from the end so earlier offsets stay valid. Where a longer name of SOMEONE ELSE also matches ("@Lan
		// Anh" while removing "Lan"), the token belongs to them and stays.
		var cutList = [];
		for (var idx = lowered.length - 1; idx >= 0; idx--) {
			if (lowered.charAt(idx) !== '@') continue;
			var bestMatch = 0;
			isMine.forEach(function (cnt) {
				if (cnt.length > bestMatch && atPos(idx, cnt)) bestMatch = cnt.length;
			});
			if (!bestMatch) continue;
			if (
				otherList.some(function (cnt) {
					return cnt.length > bestMatch && atPos(idx, cnt);
				})
			)
				continue;
			cutList.push([idx, bestMatch]);
		}
		cutList.forEach(function (ctr) {
			var endIndex = ctr[0] + 1 + ctr[1];
			if (tm.charAt(endIndex) === ' ') endIndex++;
			tm = tm.slice(0, ctr[0]) + tm.slice(endIndex);
		});
		return {
			text: tm,
			picked: (pickedSet || []).filter(function (part) {
				return !(part && typeof part === 'object' ? part.key === keyName : part === keyName);
			}),
		};
	}

	// "Calling:" row above the composer: one removable chip per member that will be called.
	function callsHtml(keyList, memberList, everything) {
		if (!(keyList || []).length) return '';
		if (everything) {
			// @all gets a single chip whose x removes "@all" from the text.
			return (
				'<span class="tm-calls-label">' +
				escapeHtml(tr('teams.calls')) +
				'</span><span class="tm-call">' +
				'<span class="tm-sug-all" aria-hidden="true">' +
				iconSvg('users') +
				'</span><span class="tm-call-name">@' +
				EVERYONE_TOKEN +
				' (' +
				keyList.length +
				')</span><button type="button" class="tm-call-x" data-unmention="*all" aria-label="' +
				escapeHtml(tr('teams.uncall', { name: '@' + EVERYONE_TOKEN })) +
				'">' +
				iconSvg('x') +
				'</button></span>'
			);
		}
		return (
			'<span class="tm-calls-label">' +
			escapeHtml(tr('teams.calls')) +
			'</span>' +
			keyList
				.map(function (key) {
					var msg = findMember(memberList, key) || { name: key };
					return (
						'<span class="tm-call">' +
						agentAvatarMarkup(msg, 20) +
						'<span class="tm-call-name">@' +
						escapeHtml(msg.name || msg.slug || key) +
						'</span><button type="button" class="tm-call-x" data-unmention="' +
						escapeHtml(key) +
						'" aria-label="' +
						escapeHtml(tr('teams.uncall', { name: msg.name || msg.slug || key })) +
						'">' +
						iconSvg('x') +
						'</button></span>'
					);
				})
				.join('')
		);
	}

	function mentionsFromText(textVal, memberList, pickedSet) {
		return mentionScan(textVal, memberList, pickedSet).keys;
	}

	// Hint line under the composer, shown only when Assign as job is on or too many people are called.
	function composerHint(stateObj) {
		var capVal = Number(stateObj.cap || 3);
		var mentionSet = stateObj.mentions || [];
		if ((stateObj.ambiguous || []).length)
			return { ok: false, text: tr('teams.mention_ambiguous', { name: stateObj.ambiguous[0] }) };
		if (stateObj.all) return { ok: true, text: tr('teams.hint_all', { n: mentionSet.length }) };
		if (mentionSet.length > capVal)
			return { ok: false, text: tr('teams.hint_cap', { cap: capVal }) };
		if (!stateObj.asJob) return { ok: true, text: '' };
		if (mentionSet.length) {
			var nameList = mentionSet
				.map(function (key) {
					return displayName(stateObj.members, key);
				})
				.join(', ');
			return { ok: true, text: tr('teams.hint_job_direct', { names: nameList }) };
		}
		if (!stateObj.leaderKey) return { ok: true, text: tr('teams.hint_job_noleader') };
		return {
			ok: true,
			text: tr('teams.hint_job_general', {
				name: displayName(stateObj.members, stateObj.leaderKey),
			}),
		};
	}

	function newClientId() {
		try {
			if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
		} catch (ev) {
			// older browsers continue below
		}
		return 'c' + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
	}

	// ---- Team tab ----

	function resetLabel(isOn) {
		return tr(isOn ? 'resonance.t0_state_on' : 'resonance.t0_state_off');
	}

	// One row per member (full name, role below); tapping opens its actions. The model line shows engine and
	// model, marked when the member follows the main model.
	function memberModelText(msg) {
		var it = msg && msg.model;
		if (!it || !it.label) return '';
		var textVal = it.model && it.model !== it.label ? it.label + ' · ' + it.model : it.label;
		return it.main ? tr('teams.model_main', { model: textVal }) : textVal;
	}

	function membersHtml(teamObj, agentList, openKeyName) {
		// The deputy (coordinator) sits right under the owner on a tinted row with a badge.
		var memberItem = (teamObj.members || []).slice().sort(function (item, other) {
			return (
				(other.agent_key === teamObj.leader_key ? 1 : 0) -
				(item.agent_key === teamObj.leader_key ? 1 : 0)
			);
		});
		var rowList = memberItem
			.map(function (msg) {
				var leaderMember = msg.agent_key === teamObj.leader_key;
				var open = openKeyName === msg.agent_key;
				var subText = [tr(leaderMember ? 'teams.leader_role' : 'teams.member')];
				if (msg.resonance_enabled) subText.push(resetLabel(true));
				var modelName = memberModelText(msg);
				return (
					'<div class="tm-mrow' +
					(leaderMember ? ' tm-mrow-lead' : '') +
					'"><button type="button" class="tm-mhead" data-expand="' +
					escapeHtml(msg.agent_key) +
					'" aria-expanded="' +
					(open ? 'true' : 'false') +
					'">' +
					agentAvatarMarkup(msg, 34) +
					'<span class="tm-mtext"><span class="tm-mname">' +
					escapeHtml(msg.name || msg.slug) +
					'</span><span class="tm-mrole">' +
					escapeHtml(subText.join(' · ')) +
					'</span>' +
					(modelName
						? '<span class="tm-mmodel" title="' +
							escapeHtml(modelName) +
							'">' +
							iconSvg('cpu') +
							'<span>' +
							escapeHtml(modelName) +
							'</span></span>'
						: '') +
					'</span>' +
					(leaderMember
						? '<span class="tmp-badge tm-lead-badge">' +
							iconSvg('star') +
							'<span>' +
							escapeHtml(tr('teams.leader')) +
							'</span></span>'
						: '') +
					'<span class="tm-chev" aria-hidden="true">' +
					iconSvg('chevron-down') +
					'</span></button>' +
					'<div class="tm-mact"' +
					(open ? '' : ' hidden') +
					'>' +
					'<label class="tm-rs"><input type="checkbox" class="tm-rs-toggle" data-slug="' +
					escapeHtml(msg.slug) +
					'"' +
					(msg.resonance_enabled ? ' checked' : '') +
					' aria-label="' +
					escapeHtml(resetLabel(msg.resonance_enabled)) +
					'"><span>' +
					escapeHtml(resetLabel(msg.resonance_enabled)) +
					'</span></label>' +
					'<label class="tm-rs"><input type="checkbox" class="tm-managed-toggle" data-key="' +
					escapeHtml(msg.agent_key) +
					'"' +
					(msg.managed ? ' checked' : '') +
					'><span>' +
					escapeHtml(tr('teams.managed')) +
					'</span></label>' +
					'<span class="tm-actions">' +
					(msg.slug
						? '<button type="button" class="ws-btn" data-agent-chat="' +
							escapeHtml(msg.slug) +
							'">' +
							iconSvg('message-circle') +
							escapeHtml(tr('teams.chat_private')) +
							'</button>' +
							'<button type="button" class="ws-btn" data-agent-edit="' +
							escapeHtml(msg.slug) +
							'">' +
							iconSvg('settings') +
							escapeHtml(tr('teams.agent_settings_short')) +
							'</button>'
						: '') +
					(leaderMember
						? '<button type="button" class="ws-btn" data-leader="">' +
							escapeHtml(tr('teams.remove_leader')) +
							'</button>'
						: '<button type="button" class="ws-btn" data-leader="' +
							escapeHtml(msg.agent_key) +
							'">' +
							escapeHtml(tr('teams.make_leader')) +
							'</button>') +
					'<button type="button" class="ws-btn" data-remove="' +
					escapeHtml(msg.agent_key) +
					'">' +
					escapeHtml(tr('teams.remove')) +
					'</button></span>' +
					// per-team proactive pulse, filled in by agent-pulse.js after render
					(open && msg.slug
						? '<div class="tm-pulse" data-pulse-slug="' +
							escapeHtml(msg.slug) +
							'" data-pulse-ctx="team:' +
							escapeHtml(teamObj.team_id) +
							'"></div>'
						: '') +
					// the assistant's speak / wait / stay-silent decisions in this team; agent-judge-ui.js renders them when
					// the row opens
					(open && msg.slug
						? '<div class="agj-host" data-judge-slug="' +
							escapeHtml(msg.slug) +
							'" data-judge-ctx="team:' +
							escapeHtml(teamObj.team_id || '') +
							'"></div>'
						: '') +
					'</div></div>'
				);
			})
			.join('');
		// Add people: the multi-select picker with accent-free search and tag filter.
		var addition =
			'<div class="tm-add"><button type="button" class="ws-btn tm-add-open">' +
			iconSvg('users') +
			escapeHtml(tr('teams.pick.add_open')) +
			'</button></div>';
		// The owner heads the list, apart from the AI coordinator. The creator identity comes from the server
		// (team.creator, from the signed-in session), never from the page.
		var crumb = (teamObj && teamObj.creator) || {};
		var ownerName = tr('teams.pick.you') + (crumb.name ? ' (' + crumb.name + ')' : '');
		var youVal =
			'<div class="tm-mrow tm-mrow-you"><div class="tm-mhead tm-mhead-static">' +
			'<span class="tmp-face tmp-initial tmp-you" aria-hidden="true">' +
			escapeHtml(tr('teams.pick.you').charAt(0)) +
			'</span>' +
			'<span class="tm-mtext"><span class="tm-mname">' +
			escapeHtml(ownerName) +
			'</span><span class="tm-mrole">' +
			escapeHtml(tr('teams.pick.you_role')) +
			'</span></span><span class="tmp-badge">' +
			escapeHtml(tr('teams.pick.owner_badge')) +
			'</span></div></div>';
		return youVal + rowList + addition;
	}

	// Effective autonomy level: 1 (ask first), 2, 3, or "custom". Only the maximum ceilings, interrupt right
	// and providers are compared; a leader adjusting inside the allowed range does not change the level.
	function levelOf(teamObj) {
		var authority = teamObj && teamObj.authority && teamObj.authority.authority;
		if (!authority) return 1;
		var grp = authority.grant || {},
			ceilingMap = grp.ceilings || {};
		if ((grp.providers_unlimited || []).length) return 'custom';
		var isSecond =
			!grp.can_interrupt &&
			AUTHORITY_CAPS.every(function (key) {
				return ceilingMap[key] === LEVEL_TWO_CEILINGS[key];
			});
		var isThird =
			!!grp.can_interrupt &&
			AUTHORITY_CAPS.every(function (key) {
				return ceilingMap[key] && typeof ceilingMap[key] === 'object' && ceilingMap[key].unlimited;
			});
		return isSecond ? 2 : isThird ? 3 : 'custom';
	}

	// Grant payload for levels 2 and 3 (POST /teams/{id}/authority mode=full). Level 1 revokes and has none.
	function grantFor(levelVal) {
		if (levelVal === 2) {
			return {
				caps: {},
				ceilings: Object.assign({}, LEVEL_TWO_CEILINGS),
				can_interrupt: false,
				providers_unlimited: [],
				billing: 'subscription',
			};
		}
		if (levelVal === 3) {
			var ceilingMap = {};
			AUTHORITY_CAPS.forEach(function (key) {
				ceilingMap[key] = { unlimited: true };
			});
			return {
				caps: {},
				ceilings: ceilingMap,
				can_interrupt: true,
				providers_unlimited: [],
				billing: 'subscription',
			};
		}
		return null;
	}

	// A named radio group (fieldset + legend) so screen readers read the question with every option.
	function levelsHtml(teamObj) {
		var legendMarkup =
			'<legend class="tm-qhead">' + escapeHtml(tr('teams.level_title')) + '</legend>';
		if (!teamObj.leader_key) {
			return (
				'<fieldset class="tm-levels">' +
				legendMarkup +
				'<div class="tm-note-line">' +
				escapeHtml(tr('teams.level_need_leader')) +
				'</div></fieldset>'
			);
		}
		var levelNo = levelOf(teamObj);
		// the (i) in the legend explains each level; options keep short names
		legendMarkup =
			'<legend class="tm-qhead">' +
			escapeHtml(tr('teams.level_title')) +
			infoButton() +
			'</legend>' +
			infoBlock(
				LEVEL_LIST.map(function (LIMITS) {
					return (
						'<div><b>' +
						escapeHtml(tr(LIMITS.key)) +
						'</b>: ' +
						escapeHtml(tr(LIMITS.desc)) +
						'</div>'
					);
				}).join(''),
			);
		return (
			'<fieldset class="tm-levels">' +
			legendMarkup +
			LEVEL_LIST.map(function (LIMITS) {
				return (
					'<label class="tm-level"><input type="radio" name="tm-level" value="' +
					LIMITS.n +
					'"' +
					(levelNo === LIMITS.n ? ' checked' : '') +
					'><span class="tm-level-body"><strong>' +
					escapeHtml(tr(LIMITS.key)) +
					'</strong></span></label>'
				);
			}).join('') +
			(levelNo === 'custom'
				? '<div class="tm-sub">' + escapeHtml(tr('teams.level_custom')) + '</div>'
				: '') +
			'</fieldset>'
		);
	}

	function usageMarkup(teamObj) {
		var unreadObj = teamObj.usage;
		if (!unreadObj) return '';
		return (
			'<div class="tm-usage">' +
			escapeHtml(
				unreadObj.cap === null || unreadObj.cap === undefined
					? tr('teams.usage_today_unl', { n: unreadObj.today })
					: tr('teams.usage_today', { n: unreadObj.today, cap: unreadObj.cap }),
			) +
			'</div>'
		);
	}

	// Team name, description, picture and pause switch. Every field saves itself (text on blur, switch at
	// once); there is no Save button.
	function settingsFormHtml(teamObj) {
		// Team picture: collage of members by default; uploading replaces it immediately.
		var avatarUi = typeof window !== 'undefined' && window.NaotaAvatar;
		// Tapping an uploaded picture zooms it (NaotaAvatar.zoom); the collage has nothing to zoom.
		var faceEl = teamAvatarHtml(teamObj, 56);
		if (
			avatarUi &&
			avatarUi.zoomButtonHtml &&
			typeof teamObj.avatar_image === 'string' &&
			OWNER_NAMES.test(teamObj.avatar_image)
		)
			faceEl = avatarUi.zoomButtonHtml(faceEl);
		var avatarEl =
			avatarUi && avatarUi.uploadRowHtml
				? '<div class="tm-field tm-ava-set"><span>' +
					escapeHtml(tr('teams.avatar')) +
					'</span><div class="tm-ava-row">' +
					faceEl +
					'<div class="tm-ava-acts">' +
					avatarUi.uploadRowHtml(!!teamObj.avatar_image, tr('teams.avatar_use_faces')) +
					'</div></div></div>'
				: '';
		var isOff = teamObj.status === 'archived' ? ' disabled' : '';
		return (
			'<form class="tm-form" onsubmit="return false">' +
			avatarEl +
			'<label class="tm-field"><span>' +
			escapeHtml(tr('teams.name')) +
			'</span><input name="tm-set-name" data-team-field="name" value="' +
			escapeHtml(teamObj.name) +
			'"' +
			isOff +
			'></label>' +
			'<label class="tm-field"><span>' +
			escapeHtml(tr('teams.description')) +
			'</span><textarea name="tm-set-desc" data-team-field="description" rows="2"' +
			isOff +
			'>' +
			escapeHtml(teamObj.description) +
			'</textarea></label>' +
			'<label class="tm-rs tm-pause-row"><input type="checkbox" class="tm-pause-toggle"' +
			(teamObj.status === 'paused' ? ' checked' : '') +
			isOff +
			'><span>' +
			escapeHtml(tr('teams.pause_team')) +
			'</span></label></form>'
		);
	}

	// Danger zone at the bottom: Archive (or Reopen) and Delete, set apart in red.
	function dangerZoneHtml(teamObj) {
		var archivedRows = teamObj.status === 'archived';
		return (
			'<section class="tm-sec tm-danger-zone" aria-label="' +
			escapeHtml(tr('teams.danger_zone')) +
			'"><div class="tm-actions">' +
			(archivedRows
				? '<button type="button" class="ws-btn" data-team-unarchive="1">' +
					iconSvg('archive-restore') +
					escapeHtml(tr('teams.unarchive_team')) +
					'</button>'
				: '<button type="button" class="ws-btn tm-danger" data-team-archive="1">' +
					iconSvg('archive') +
					escapeHtml(tr('teams.archive_team')) +
					'</button>') +
			'<button type="button" class="ws-btn tm-danger" data-delete-team="' +
			escapeHtml(teamObj.team_id) +
			'">' +
			iconSvg('trash-2') +
			escapeHtml(tr('teams.delete_team')) +
			'</button></div></section>'
		);
	}

	// Numeric team limits with a Save button at the end.
	function capsFormHtml(teamObj) {
		var capMap = teamObj.caps || {};
		var capLines = OWNER_CAP_FIELDS.map(function (key) {
			var unlimited = OWNER_UNLIMITED.indexOf(key) >= 0;
			var isUnlimited = unlimited && capMap[key] === null;
			// Caps that can be unlimited have their own checkbox; null means unlimited rather than a huge number.
			return (
				'<div class="tm-field tm-cap"><label class="tm-cap-num"><span>' +
				escapeHtml(tr(CAP_LABEL_KEYS[key])) +
				'</span><input type="number" min="0" name="tm-cap-' +
				key +
				'" value="' +
				escapeHtml(capMap[key] == null ? '' : capMap[key]) +
				'"' +
				(isUnlimited ? ' disabled' : '') +
				'></label>' +
				(unlimited
					? '<label class="tm-unl"><input type="checkbox" name="tm-cap-' +
						key +
						'-unl"' +
						(isUnlimited ? ' checked' : '') +
						'> ' +
						escapeHtml(tr('teams.auth.unlimited')) +
						'</label>'
					: '') +
				'</div>'
			);
		}).join('');
		capLines += CAP_MODE_FIELDS.map(function (key) {
			var current = capMap[key] === 0 ? '0' : '1';
			return (
				'<label class="tm-field tm-cap"><span>' +
				escapeHtml(tr(CAP_LABEL_KEYS[key])) +
				'</span><select name="tm-cap-' +
				key +
				'">' +
				'<option value="1"' +
				(current === '1' ? ' selected' : '') +
				'>' +
				escapeHtml(tr(MODE_LABEL_KEYS[key][0])) +
				'</option>' +
				'<option value="0"' +
				(current === '0' ? ' selected' : '') +
				'>' +
				escapeHtml(tr(MODE_LABEL_KEYS[key][1])) +
				'</option>' +
				'</select></label>'
			);
		}).join('');
		return (
			'<form class="tm-form tm-caps-form" onsubmit="return false"><div class="tm-qhead">' +
			escapeHtml(tr('teams.caps')) +
			'</div>' +
			(teamObj.quality_policy &&
			teamObj.quality_policy.enabled &&
			teamObj.quality_policy.limit_migration === 'observe'
				? '<div class="tm-qhead">' +
					escapeHtml(tr('teams.quality.observe')) +
					infoButton() +
					'</div>' +
					infoBlock(escapeHtml(tr('teams.quality.caps_explain')))
				: '') +
			// While the leader has autonomy, the grant's numbers win; say so instead of showing "Saved" with no effect.
			(teamObj.authority && teamObj.authority.authority
				? '<div class="tm-note-line">' + escapeHtml(tr('teams.caps_full_note')) + '</div>'
				: '') +
			capLines +
			'<button type="button" class="ws-btn tm-caps-save">' +
			escapeHtml(tr('teams.save')) +
			'</button></form>'
		);
	}

	function capLabel(val) {
		return val === null || val === undefined ? tr('teams.auth.unlimited') : String(val);
	}

	function limitText(it) {
		if (it.unit === 'rule') return '';
		if (it.unit === 'mode') {
			var mlVal = MODE_LABEL_KEYS[it.key] || MODE_LABEL_KEYS.judge_off_batch;
			return tr(it.value === 0 ? mlVal[1] : mlVal[0]);
		}
		if (it.value === null || it.value === undefined) return tr('teams.auth.unlimited');
		if (it.unit === 'seconds') {
			return it.value >= 60 && it.value % 60 === 0
				? tr('teams.limits.minutes', { n: it.value / 60 })
				: tr('teams.limits.seconds', { n: it.value });
		}
		if (it.unit === 'percent') return tr('pulse.percent', { n: it.value });
		if (it.unit === 'tier') return tr(PULSE_TIER_KEYS[it.value] || 'pulse.tier_1');
		return String(it.value);
	}

	// Every team limit from the server's authority.limits: owner-editable, leader-editable with full authority,
	// fixed by the server, set by the provider. There is no "remove all limits" option.
	function limitsHtml(teamObj) {
		var rowList = (teamObj.authority && teamObj.authority.limits) || [];
		if (!rowList.length) return '';
		var bodyEl = LIMIT_GROUPS.map(function (category) {
			var isMine = rowList.filter(function (it) {
				return it.category === category.id;
			});
			if (!isMine.length) return '';
			var isOff = category.id === 'leader' && !isMine[0].granted;
			// The model plan caveat sits behind the (i) next to the leader heading.
			var modelNoteText =
				category.id === 'leader' &&
				!isOff &&
				isMine.some(function (it) {
					return it.model_turns;
				});
			var itemList = isMine
				.map(function (it) {
					var labelText = tr(
						category.id === 'owner' || category.id === 'leader'
							? CAP_LABEL_KEYS[it.key] || AUTHORITY_CAP_KEYS[it.key] || LIMIT_LABEL_KEYS[it.key]
							: LIMIT_LABEL_KEYS[it.key],
					);
					var val =
						category.id === 'leader'
							? !it.granted
								? ''
								: it.editable
									? tr('teams.limits.leader_max', { v: limitText(it) })
									: tr('teams.limits.leader_locked')
							: limitText(it);
					var unlimited =
						category.id === 'owner' && it.unlimited_ok
							? ' (' + tr('teams.limits.unl_ok') + ')'
							: '';
					return (
						'<li class="tm-limit"><span class="tm-limit-k">' +
						escapeHtml(labelText) +
						'</span>' +
						(val ? ': <span class="tm-limit-v">' + escapeHtml(val) + '</span>' : '') +
						escapeHtml(unlimited) +
						'</li>'
					);
				})
				.join('');
			return (
				'<div class="tm-limits-cat"><div class="tm-limits-head">' +
				escapeHtml(tr(category.key)) +
				(modelNoteText ? infoButton() : '') +
				'</div>' +
				(isOff
					? '<div class="tm-limits-note">' + escapeHtml(tr('teams.limits.leader_off')) + '</div>'
					: '') +
				(modelNoteText ? infoBlock(escapeHtml(tr('teams.limits.leader_model_note'))) : '') +
				'<ul class="tm-limits-list">' +
				itemList +
				'</ul></div>'
			);
		}).join('');
		return (
			'<section class="tm-limits" aria-label="' +
			escapeHtml(tr('teams.limits.title')) +
			'"><div class="tm-qhead">' +
			escapeHtml(tr('teams.limits.title')) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.limits.intro'))) +
			bodyEl +
			'</section>'
		);
	}

	function capFields(nameText, val, noUnlimited) {
		var unlimited = !!(val && typeof val === 'object' && val.unlimited);
		var numVal =
			!unlimited && val !== null && val !== undefined && typeof val !== 'object' ? String(val) : '';
		if (noUnlimited)
			return (
				'<input type="number" min="0" name="' + nameText + '" value="' + escapeHtml(numVal) + '">'
			);
		return (
			'<input type="number" min="0" name="' +
			nameText +
			'" value="' +
			escapeHtml(numVal) +
			'"' +
			(unlimited ? ' disabled' : '') +
			'>' +
			'<label class="tm-unl"><input type="checkbox" name="' +
			nameText +
			'-unl"' +
			(unlimited ? ' checked' : '') +
			'> ' +
			escapeHtml(tr('teams.auth.unlimited')) +
			'</label>'
		);
	}

	// Detailed grant box: scope, team-managed agents, unlimited providers, billing source, caps and ceilings,
	// interrupt right, and the fixed caps (always listed).
	function authorityHtml(teamObj) {
		var viewObj = teamObj.authority || {};
		var authority = viewObj.authority;
		var grantObj = (authority && authority.grant) || {};
		var effective = viewObj.effective_caps || teamObj.caps || {};
		var leaderKey = teamObj.leader_key ? displayName(teamObj.members, teamObj.leader_key) : '';
		var isManaged = (teamObj.members || [])
			.filter(function (msg) {
				return msg.managed;
			})
			.map(function (msg) {
				return msg.name || msg.slug;
			});
		var statusVal = authority
			? tr('teams.auth.on', {
					name: leaderKey,
					when: new Date(authority.granted_at * 1000).toLocaleString(),
				})
			: tr('teams.auth.off');
		var nowMs = AUTHORITY_CAPS.map(function (key) {
			return tr(AUTHORITY_CAP_KEYS[key]) + ': ' + capLabel(effective[key]);
		}).join(' · ');
		var rowList = AUTHORITY_CAPS.concat(AUTHORITY_JUDGE_CAPS)
			.map(function (key) {
				return (
					'<div class="tm-field tm-auth-cap"><span>' +
					escapeHtml(tr(AUTHORITY_CAP_KEYS[key])) +
					'</span>' +
					'<span class="tm-auth-pair"><span class="tm-auth-lbl">' +
					escapeHtml(tr('teams.auth.cap_value')) +
					'</span>' +
					capFields('tm-auth-cap-' + key, (grantObj.caps || {})[key], key === 'volunteer_k') +
					'</span>' +
					'<span class="tm-auth-pair"><span class="tm-auth-lbl">' +
					escapeHtml(tr('teams.auth.cap_ceiling')) +
					'</span>' +
					capFields('tm-auth-ceil-' + key, (grantObj.ceilings || {})[key], key === 'volunteer_k') +
					'</span></div>'
				);
			})
			.join('');
		var permitted = {};
		(grantObj.providers_unlimited || []).forEach(function (it) {
			permitted[it] = true;
		});
		var provider = PROVIDER_LIST.map(function (it) {
			return (
				'<label class="tm-unl"><input type="checkbox" name="tm-auth-prov" value="' +
				escapeHtml(it.id) +
				'"' +
				(permitted[it.id] ? ' checked' : '') +
				'> ' +
				escapeHtml(tr(it.key)) +
				'</label>'
			);
		}).join('');
		var billing = ['subscription', 'api']
			.map(function (other) {
				return (
					'<label class="tm-radio"><input type="radio" name="tm-auth-bill" value="' +
					other +
					'"' +
					((grantObj.billing || 'subscription') === other ? ' checked' : '') +
					'><span>' +
					escapeHtml(tr(other === 'api' ? 'teams.auth.billing_api' : 'teams.auth.billing_sub')) +
					'</span></label>'
				);
			})
			.join('');
		var isFixed = PINNED_KEYS.map(function (key) {
			return '<li>' + escapeHtml(tr(key)) + '</li>';
		}).join('');
		if (!teamObj.leader_key) {
			return (
				'<section class="tm-auth"><div class="tm-qhead">' +
				escapeHtml(tr('teams.auth.title')) +
				'</div>' +
				'<div class="tm-note-line">' +
				escapeHtml(tr('teams.auth.need_leader')) +
				'</div></section>'
			);
		}
		return (
			'<section class="tm-auth" aria-label="' +
			escapeHtml(tr('teams.auth.title')) +
			'"><div class="tm-qhead">' +
			escapeHtml(tr('teams.auth.title')) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.auth.scope'))) +
			'<div class="tm-auth-status' +
			(authority ? ' tm-auth-on' : '') +
			'">' +
			escapeHtml(statusVal) +
			'</div>' +
			'<div class="tm-react-sub">' +
			escapeHtml(tr('teams.auth.now', { caps: nowMs })) +
			'</div>' +
			'<div class="tm-react-sub">' +
			escapeHtml(
				isManaged.length
					? tr('teams.auth.managed', { names: isManaged.join(', ') })
					: tr('teams.auth.managed_none'),
			) +
			'</div>' +
			'<div class="tm-qhead">' +
			escapeHtml(tr('teams.auth.caps_head')) +
			'</div>' +
			rowList +
			'<div class="tm-field"><span>' +
			escapeHtml(tr('teams.auth.providers')) +
			'</span>' +
			provider +
			'</div>' +
			'<div class="tm-field"><span>' +
			escapeHtml(tr('teams.auth.billing')) +
			'</span>' +
			billing +
			'</div>' +
			'<label class="tm-unl"><input type="checkbox" name="tm-auth-interrupt"' +
			(grantObj.can_interrupt ? ' checked' : '') +
			'> ' +
			escapeHtml(tr('teams.auth.interrupt')) +
			'</label>' +
			'<div class="tm-react-sub">' +
			escapeHtml(tr('teams.auth.fixed')) +
			'</div><ul class="tm-auth-fixed">' +
			isFixed +
			'</ul>' +
			'<div class="tm-actions"><button type="button" class="ws-btn tm-auth-save">' +
			escapeHtml(tr(authority ? 'teams.auth.update' : 'teams.auth.grant')) +
			'</button>' +
			(authority
				? '<button type="button" class="ws-btn tm-auth-revoke">' +
					escapeHtml(tr('teams.auth.revoke')) +
					'</button>'
				: '') +
			'</div></section>'
		);
	}

	// Reads the grant box into the payload for POST /teams/{id}/authority. Empty or unchecked fields are
	// omitted (defaults apply; a missing ceiling means the leader cannot move that cap).
	function readGrant(rootEl) {
		function byIdEl(nameText) {
			var boxEl = rootEl.querySelector('[name="' + nameText + '-unl"]');
			if (boxEl && boxEl.checked) return { unlimited: true };
			var field = rootEl.querySelector('[name="' + nameText + '"]');
			var val = field ? String(field.value).trim() : '';
			return val === '' ? undefined : Number(val);
		}
		var capMap = {},
			ceilingList = {};
		AUTHORITY_CAPS.concat(AUTHORITY_JUDGE_CAPS).forEach(function (key) {
			var ctr = byIdEl('tm-auth-cap-' + key),
				ln = byIdEl('tm-auth-ceil-' + key);
			if (ctr !== undefined) capMap[key] = ctr;
			if (ln !== undefined) ceilingList[key] = ln;
		});
		var billing = rootEl.querySelector('input[name="tm-auth-bill"]:checked');
		var interruptedSet = rootEl.querySelector('input[name="tm-auth-interrupt"]');
		return {
			caps: capMap,
			ceilings: ceilingList,
			providers_unlimited: Array.prototype.map.call(
				rootEl.querySelectorAll('input[name="tm-auth-prov"]:checked'),
				function (it) {
					return it.value;
				},
			),
			billing: billing ? billing.value : 'subscription',
			can_interrupt: !!(interruptedSet && interruptedSet.checked),
		};
	}

	// In-team search results: each row jumps to its message and shows sender and excerpt.
	function searchResultsHtml(resultList, memberList, queryText) {
		if (resultList === null || resultList === undefined) return '';
		if (!resultList.length)
			return (
				'<div class="tm-search-none">' +
				escapeHtml(tr('teams.search_none', { q: queryText || '' })) +
				'</div>'
			);
		return (
			'<div class="tm-search-count">' +
			escapeHtml(tr('teams.search_results', { n: resultList.length })) +
			'</div>' +
			resultList
				.map(function (it) {
					var whoVal =
						it.author_kind === 'owner'
							? tr('teams.owner')
							: it.author_kind === 'agent'
								? displayName(memberList, it.author_ref)
								: tr('teams.system');
					return (
						'<button type="button" class="tm-search-hit" data-jump="' +
						escapeHtml(it.id) +
						'" data-ts="' +
						escapeHtml(it.ts) +
						'">' +
						'<span class="tm-who">' +
						escapeHtml(whoVal) +
						'</span> ' +
						'<span class="tm-search-snip">' +
						escapeHtml(it.snippet) +
						'</span></button>'
					);
				})
				.join('')
		);
	}

	function startOfDay() {
		var data = new Date();
		data.setHours(0, 0, 0, 0);
		return data.getTime() / 1000;
	}

	function turnsHtml(turnList, teamObj) {
		var countedSet = (turnList || []).filter(function (tm) {
			return tm.status !== 'refunded';
		});
		var todayStart = countedSet.filter(function (tm) {
			return Number(tm.created_at) >= startOfDay();
		}).length;
		var perAgent = {},
			perRole = {};
		countedSet.forEach(function (tm) {
			perAgent[tm.agent_key] = (perAgent[tm.agent_key] || 0) + 1;
			var rankKey = TURN_ROLE_KEYS[tm.role] || tm.role;
			perRole[rankKey] = (perRole[rankKey] || 0) + 1;
		});
		var listEl = function (objVal, labelText) {
			return Object.keys(objVal)
				.map(function (key) {
					return escapeHtml(labelText(key)) + ' ' + objVal[key];
				})
				.join(' · ');
		};
		return (
			'<div class="tm-turns"><div class="tm-qhead">' +
			escapeHtml(
				tr('teams.turns_today', { n: todayStart, cap: capLabel((teamObj.caps || {}).daily_turns) }),
			) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.turns_note'))) +
			'<div>' +
			escapeHtml(tr('teams.turns_by_agent')) +
			': ' +
			listEl(perAgent, function (key) {
				return displayName(teamObj.members, key);
			}) +
			'</div>' +
			'<div>' +
			escapeHtml(tr('teams.turns_by_role')) +
			': ' +
			listEl(perRole, function (key) {
				return tr(key);
			}) +
			'</div></div>'
		);
	}

	// Department mandate (team_mandate.py). Kinds, levels and states use literal keys for test_i18n.
	var MANDATE_KINDS = ['file_changed', 'job_failed', 'test_failing', 'connection_down'];
	var MANDATE_KIND_KEYS = {
		file_changed: 'teams.md.kind.file_changed',
		job_failed: 'teams.md.kind.job_failed',
		test_failing: 'teams.md.kind.test_failing',
		connection_down: 'teams.md.kind.connection_down',
	};
	var MANDATE_LEVELS = ['watch', 'propose', 'approve', 'act'];
	var MANDATE_LEVEL_KEYS = {
		watch: 'teams.md.level.watch',
		propose: 'teams.md.level.propose',
		approve: 'teams.md.level.approve',
		act: 'teams.md.level.act',
	};
	var MANDATE_STATUS_KEYS = {
		off: 'teams.md.st.off',
		active: 'teams.md.st.active',
		paused: 'teams.md.st.paused',
		revoked: 'teams.md.st.revoked',
	};
	var MANDATE_SOURCE_KEYS = {
		ok: 'teams.md.src.ok',
		missing: 'teams.md.src.missing',
		never: 'teams.md.src.never',
	};
	var OPPORTUNITY_STATE_KEYS = {
		proposed: 'teams.md.opp.proposed',
		enqueued: 'teams.md.opp.enqueued',
		asked: 'teams.md.opp.asked',
		rejected: 'teams.md.opp.rejected',
		expired: 'teams.md.opp.expired',
		dismissed: 'teams.md.opp.dismissed',
		watched: 'teams.md.opp.watched',
		open: 'teams.md.opp.proposed',
		accepting: 'teams.md.opp.enqueued',
	};

	function mandateLevelOf(msg, kindName) {
		var item = (msg && msg.autonomy) || {};
		if ((item.act || []).indexOf(kindName) >= 0) return 'act';
		if ((item.approve || []).indexOf(kindName) >= 0) return 'approve';
		if ((item.propose || []).indexOf(kindName) >= 0) return 'propose';
		return 'watch';
	}

	function mandateFormMarkup(msg) {
		msg = msg || {};
		var other = msg.budget || {};
		// `helpText` folds into an (i) beside the label. The label's for= keeps the textarea as its control so the
		// (i) does not take the click.
		var textArea = function (nameText, keyName, readValue, rowList, helpText) {
			return (
				'<label class="tm-field" for="' +
				nameText +
				'"><span>' +
				escapeHtml(tr(keyName)) +
				(helpText ? infoButton() : '') +
				'</span><textarea id="' +
				nameText +
				'" name="' +
				nameText +
				'" rows="' +
				(rowList || 2) +
				'">' +
				escapeHtml(readValue || '') +
				'</textarea></label>' +
				(helpText ? infoBlock(escapeHtml(tr(helpText))) : '')
			);
		};
		var numVal = function (nameText, keyName, readValue) {
			return (
				'<label class="tm-field tm-cap"><span>' +
				escapeHtml(tr(keyName)) +
				'</span><input type="number" min="0" name="' +
				nameText +
				'" value="' +
				escapeHtml(readValue == null ? '' : readValue) +
				'"></label>'
			);
		};
		var levelList = MANDATE_KINDS.map(function (key) {
			var current = mandateLevelOf(msg, key);
			return (
				'<label class="tm-field tm-cap"><span>' +
				escapeHtml(tr(MANDATE_KIND_KEYS[key])) +
				'</span><select name="tm-md-lvl-' +
				key +
				'">' +
				MANDATE_LEVELS.map(function (ln) {
					return (
						'<option value="' +
						ln +
						'"' +
						(ln === current ? ' selected' : '') +
						'>' +
						escapeHtml(tr(MANDATE_LEVEL_KEYS[ln])) +
						'</option>'
					);
				}).join('') +
				'</select></label>'
			);
		}).join('');
		return (
			'<form class="tm-form tm-md-form" onsubmit="return false">' +
			textArea('tm-md-outcome', 'teams.md.outcome', msg.outcome, 2) +
			textArea('tm-md-metrics', 'teams.md.metrics', (msg.metrics || []).join('\n'), 3) +
			textArea(
				'tm-md-sources',
				'teams.md.sources',
				(msg.sources || []).join('\n'),
				3,
				'teams.md.sources_help',
			) +
			textArea('tm-md-scope', 'teams.md.scope', msg.scope, 2) +
			numVal('tm-md-cadence', 'teams.md.cadence', msg.cadence_min || 60) +
			numVal(
				'tm-md-obs',
				'teams.md.observe_per_day',
				other.observe_per_day == null ? 48 : other.observe_per_day,
			) +
			numVal(
				'tm-md-jobs',
				'teams.md.jobs_per_day',
				other.jobs_per_day == null ? 3 : other.jobs_per_day,
			) +
			numVal('tm-md-maxopen', 'teams.md.max_open', (msg.stop || {}).max_open_jobs) +
			'<div class="tm-qhead">' +
			escapeHtml(tr('teams.md.autonomy')) +
			'</div>' +
			levelList +
			'<div class="tm-actions"><button type="button" class="ws-btn tm-primary tm-md-save">' +
			escapeHtml(tr('teams.save')) +
			'</button><button type="button" class="ws-btn" data-mandate-edit="0">' +
			escapeHtml(tr('teams.cancel')) +
			'</button></div></form>'
		);
	}

	function mandateHtml(teamObj, isEditing) {
		var msg = teamObj.mandate;
		var headEl = '<div class="tm-qhead">' + escapeHtml(tr('teams.md.title')) + '</div>';
		if (isEditing)
			return '<section class="tm-sec tm-md">' + headEl + mandateFormMarkup(msg) + '</section>';
		if (!msg) {
			// No mandate yet: title, (i) explaining mandates, and the Set button.
			return (
				'<section class="tm-sec tm-md"><div class="tm-qhead">' +
				escapeHtml(tr('teams.md.title')) +
				infoButton() +
				'</div>' +
				infoBlock(escapeHtml(tr('teams.md.none'))) +
				'<div class="tm-actions"><button type="button" class="ws-btn" data-mandate-edit="1">' +
				escapeHtml(tr('teams.md.set')) +
				'</button></div></section>'
			);
		}
		var stateObj = msg.status || 'off';
		var sourceList = (msg.sources_state || [])
			.map(function (it) {
				return (
					'<li class="tm-md-src tm-md-src-' +
					escapeHtml(it.state) +
					'"><code>' +
					escapeHtml(it.source) +
					'</code> · ' +
					escapeHtml(tr(MANDATE_SOURCE_KEYS[it.state] || MANDATE_SOURCE_KEYS.never)) +
					(it.missing ? ': ' + escapeHtml(it.missing) : '') +
					'</li>'
				);
			})
			.join('');
		var lvl0 = MANDATE_KINDS.map(function (key) {
			return (
				escapeHtml(tr(MANDATE_KIND_KEYS[key])) +
				': ' +
				escapeHtml(tr(MANDATE_LEVEL_KEYS[mandateLevelOf(msg, key)]))
			);
		}).join(' · ');
		var button = function (statusVal, keyName) {
			return (
				'<button type="button" class="ws-btn" data-mandate-status="' +
				statusVal +
				'">' +
				escapeHtml(tr(keyName)) +
				'</button>'
			);
		};
		var actList =
			stateObj === 'revoked'
				? ''
				: (stateObj === 'active'
						? button('paused', 'teams.md.pause')
						: button('active', 'teams.md.start')) + button('revoked', 'teams.md.revoke');
		return (
			'<section class="tm-sec tm-md">' +
			headEl +
			'<div class="tm-md-status tm-md-' +
			escapeHtml(stateObj) +
			'">' +
			escapeHtml(tr(MANDATE_STATUS_KEYS[stateObj] || MANDATE_STATUS_KEYS.off)) +
			' · ' +
			escapeHtml(tr('teams.md.version', { v: msg.version })) +
			'</div>' +
			'<div class="tm-md-outcome">' +
			escapeHtml(msg.outcome) +
			'</div>' +
			((msg.metrics || []).length
				? '<ul class="tm-md-metrics">' +
					msg.metrics
						.map(function (it) {
							return '<li>' + escapeHtml(it) + '</li>';
						})
						.join('') +
					'</ul>'
				: '') +
			'<div class="tm-sub">' +
			escapeHtml(tr('teams.md.sources')) +
			'</div><ul class="tm-md-srcs">' +
			sourceList +
			'</ul>' +
			'<div class="tm-sub">' +
			lvl0 +
			'</div>' +
			(msg.observing === false
				? '<div class="tm-note-line">' + escapeHtml(tr('teams.md.not_observing')) + '</div>'
				: '') +
			'<div class="tm-actions">' +
			actList +
			'<button type="button" class="ws-btn" data-mandate-edit="1">' +
			escapeHtml(tr('teams.md.edit')) +
			'</button></div></section>'
		);
	}

	// Proposal card raised by the mandate: why, evidence and the owner's two buttons.
	function opportunityCardHtml(msg) {
		var opt = (msg.meta || {}).opportunity || {};
		var stateObj = opt.status || 'proposed';
		var evt = (opt.evidence || [])
			.map(function (ev) {
				return '<li>' + escapeHtml(ev) + '</li>';
			})
			.join('');
		var footer =
			stateObj === 'proposed' || stateObj === 'open'
				? '<div class="tm-actions"><button type="button" class="ws-btn tm-primary" data-opp-decide="accept" data-opp="' +
					escapeHtml(opt.opp_id) +
					'">' +
					escapeHtml(tr('teams.md.accept')) +
					'</button><button type="button" class="ws-btn" data-opp-decide="reject" data-opp="' +
					escapeHtml(opt.opp_id) +
					'">' +
					escapeHtml(tr('teams.md.reject')) +
					'</button></div>'
				: '<div class="tm-ap-state">' +
					escapeHtml(tr(OPPORTUNITY_STATE_KEYS[stateObj] || OPPORTUNITY_STATE_KEYS.proposed)) +
					'</div>';
		return (
			'<div class="tm-ap tm-opp tm-ap-' +
			escapeHtml(stateObj) +
			'" data-mid="' +
			escapeHtml(msg.id) +
			'" role="group"><div class="tm-ap-head">' +
			iconSvg('lightbulb') +
			'<b>' +
			escapeHtml(tr('teams.md.opp_title')) +
			'</b></div>' +
			'<div>' +
			escapeHtml(opt.reason || '') +
			'</div>' +
			(opt.benefit
				? '<div class="tm-ap-row"><span class="tm-ap-k">' +
					escapeHtml(tr('teams.md.benefit')) +
					'</span><span>' +
					escapeHtml(opt.benefit) +
					'</span></div>'
				: '') +
			(evt
				? '<div class="tm-ap-k">' +
					escapeHtml(tr('teams.ap.evidence')) +
					'</div><ul class="tm-ap-ev">' +
					evt +
					'</ul>'
				: '') +
			'<div class="tm-sub"><code>' +
			escapeHtml((opt.source || '') + ':' + (opt.ref || '') + ' @ ' + (opt.version_key || '')) +
			'</code></div>' +
			footer +
			'</div>'
		);
	}

	function readMandateForm(formEl) {
		var readValue = function (cnt) {
			var node = formEl.querySelector('[name="' + cnt + '"]');
			return node ? node.value : '';
		};
		var lineList = function (cnt) {
			return readValue(cnt)
				.split('\n')
				.map(function (it) {
					return it.trim();
				})
				.filter(Boolean);
		};
		var autonomyLevel = { act: [], approve: [], propose: [] };
		MANDATE_KINDS.forEach(function (key) {
			var ln = readValue('tm-md-lvl-' + key);
			if (autonomyLevel[ln]) autonomyLevel[ln].push(key);
		});
		var bodyEl = {
			outcome: readValue('tm-md-outcome').trim(),
			metrics: lineList('tm-md-metrics'),
			sources: lineList('tm-md-sources'),
			scope: readValue('tm-md-scope').trim(),
			cadence_min: Number(readValue('tm-md-cadence')) || 60,
			budget: {
				observe_per_day: Number(readValue('tm-md-obs')),
				jobs_per_day: Number(readValue('tm-md-jobs')),
			},
			autonomy: autonomyLevel,
		};
		if (readValue('tm-md-maxopen') !== '')
			bodyEl.stop = { max_open_jobs: Number(readValue('tm-md-maxopen')) };
		return bodyEl;
	}

	var WORK_MODE_KEYS = {
		gated: ['teams.wm.gated', 'teams.wm.gated_desc'],
		full: ['teams.wm.full', 'teams.wm.full_desc'],
	};
	var APPROVAL_STATE_KEYS = {
		pending: 'teams.ap.st.pending',
		approved: 'teams.ap.st.approved',
		consumed: 'teams.ap.st.consumed',
		rejected: 'teams.ap.st.rejected',
		changes_requested: 'teams.ap.st.changes_requested',
		expired: 'teams.ap.st.expired',
		superseded: 'teams.ap.st.superseded',
		cancelled: 'teams.ap.st.cancelled',
		revoked: 'teams.ap.st.revoked',
	};

	// What the team may do outside without asking. Gated (default): outside actions wait for an approval card.
	function workModeHtml(teamObj) {
		var isFull = teamObj.work_mode === 'full';
		// the (i) next to the title explains each choice
		return (
			'<section class="tm-sec tm-wm" aria-label="' +
			escapeHtml(tr('teams.wm.title')) +
			'"><div class="tm-qhead">' +
			escapeHtml(tr('teams.wm.title')) +
			infoButton() +
			'</div>' +
			infoBlock(
				['gated', 'full']
					.map(function (msg) {
						return (
							'<div><b>' +
							escapeHtml(tr(WORK_MODE_KEYS[msg][0])) +
							'</b>: ' +
							escapeHtml(tr(WORK_MODE_KEYS[msg][1])) +
							'</div>'
						);
					})
					.join(''),
			) +
			['gated', 'full']
				.map(function (msg) {
					return (
						'<label class="tm-radio"><input type="radio" name="tm-wm" value="' +
						msg +
						'" data-work-mode="' +
						msg +
						'"' +
						((msg === 'full') === isFull ? ' checked' : '') +
						'><span><b>' +
						escapeHtml(tr(WORK_MODE_KEYS[msg][0])) +
						'</b></span></label>'
					);
				})
				.join('') +
			'</section>'
		);
	}

	// Approval request card. State always comes from the server. Two main buttons, Approve and Reply; Reply
	// opens an in-card box with Ask (chat message quoting the card, card keeps waiting), Change and Reject.
	// Each line has a quote button to ask about it. Evidence and calls fold away. The open reply box state is
	// APPROVAL_DRAFT (one card at a time), filled by the browser code.
	var APPROVAL_DRAFT = { id: '', mode: 'ask', quote: -1, draft: '' };
	var APPROVAL_MODES = [
		{
			id: 'ask',
			icon: 'circle-help',
			key: 'teams.ap.mode_ask',
			ph: 'teams.ap.ph_ask',
			send: 'teams.ap.send_ask',
			sugs: ['teams.ap.sug_ask_why', 'teams.ap.sug_ask_cost', 'teams.ap.sug_ask_other'],
		},
		{
			id: 'changes',
			icon: 'pencil',
			key: 'teams.ap.mode_changes',
			ph: 'teams.ap.changes_prompt',
			send: 'teams.ap.send_changes',
			sugs: ['teams.ap.sug_fix_smaller', 'teams.ap.sug_fix_show', 'teams.ap.sug_fix_later'],
		},
		{
			id: 'reject',
			icon: 'ban',
			key: 'teams.ap.mode_reject',
			ph: 'teams.ap.reject_prompt',
			send: 'teams.ap.send_reject',
			sugs: ['teams.ap.sug_rej_notnow', 'teams.ap.sug_rej_cost', 'teams.ap.sug_rej_wrong'],
		},
	];

	// Quotable lines of a card as [label key, text].
	function approvalRows(approval) {
		var rowList = [];
		if (approval.action) rowList.push(['teams.ap.action', approval.action]);
		if (approval.scope) rowList.push(['teams.ap.scope', approval.scope]);
		if (approval.impact) rowList.push(['teams.ap.impact', approval.impact]);
		return rowList;
	}

	// Remaining time until the deadline (seconds), or "expired".
	function apDueText(dueAt, nowMs) {
		var remaining = Number(dueAt) - (nowMs === undefined ? Date.now() / 1000 : Number(nowMs));
		if (!(remaining > 0)) return tr('teams.ap.due_over');
		if (remaining < 3600)
			return tr('teams.ap.due_min', { n: Math.max(1, Math.round(remaining / 60)) });
		if (remaining < 48 * 3600) return tr('teams.ap.due_h', { n: Math.round(remaining / 3600) });
		return tr('teams.ap.due_d', { n: Math.round(remaining / 86400) });
	}

	// Paths show their file name; the full path is in the tooltip.
	function apShortRef(ev) {
		var tm = String(ev == null ? '' : ev).trim();
		var msg = /^(.*?)([^\/\\]+\.[A-Za-z0-9]{1,8})(\s.*)?$/.exec(tm);
		return msg && /[\/\\]/.test(msg[1]) ? msg[2] + (msg[3] || '') : tm;
	}

	function approvalFoldMarkup(iconName, keyName, itemList) {
		if (!itemList.length) return '';
		return (
			'<details class="tm-ap-more"><summary>' +
			iconSvg(iconName) +
			'<span>' +
			escapeHtml(tr(keyName)) +
			'</span><span class="tm-ap-n">' +
			itemList.length +
			'</span>' +
			iconSvg('chevron-down') +
			'</summary><ul>' +
			itemList.join('') +
			'</ul></details>'
		);
	}

	// Reply box under the buttons of the card whose reply is open.
	function approvalReplyMarkup(approval, rowList, uiObj) {
		var modeVal =
			APPROVAL_MODES.filter(function (it) {
				return it.id === uiObj.mode;
			})[0] || APPROVAL_MODES[0];
		var segment = APPROVAL_MODES.map(function (it) {
			return (
				'<button type="button" role="radio" class="tm-ap-seg-b' +
				(it.id === 'reject' ? ' tm-ap-seg-rej' : '') +
				'" aria-checked="' +
				(it.id === modeVal.id ? 'true' : 'false') +
				'" data-ap-mode="' +
				it.id +
				'">' +
				iconSvg(it.icon) +
				'<span>' +
				escapeHtml(tr(it.key)) +
				'</span></button>'
			);
		}).join('');
		var qv = rowList[uiObj.quote];
		var quoteObj = qv
			? '<div class="tm-ap-qchip"><span class="tm-quote-ico" aria-hidden="true">' +
				iconSvg('quote') +
				'</span><span class="tm-ap-qbody"><b>' +
				escapeHtml(tr(qv[0])) +
				'</b> ' +
				escapeHtml(String(qv[1]).replace(/\s+/g, ' ').slice(0, 160)) +
				'</span><button type="button" class="tm-ap-qx" data-ap-unquote="1" aria-label="' +
				escapeHtml(tr('teams.ap.unquote')) +
				'" title="' +
				escapeHtml(tr('teams.ap.unquote')) +
				'">' +
				iconSvg('x') +
				'</button></div>'
			: '';
		var suggestionList = modeVal.sugs
			.map(function (key) {
				return (
					'<button type="button" class="tm-ap-sug" data-ap-sug="' +
					escapeHtml(key) +
					'">' +
					escapeHtml(tr(key)) +
					'</button>'
				);
			})
			.join('');
		return (
			'<div class="tm-ap-rp" data-ap-rp="' +
			escapeHtml(approval.approval_id) +
			'"><div class="tm-ap-seg" role="radiogroup" aria-label="' +
			escapeHtml(tr('teams.ap.reply')) +
			'">' +
			segment +
			'</div>' +
			quoteObj +
			'<textarea class="tm-ap-ta" rows="3" placeholder="' +
			escapeHtml(tr(modeVal.ph)) +
			'" aria-label="' +
			escapeHtml(tr(modeVal.ph)) +
			'"></textarea>' +
			'<div class="tm-ap-sugs">' +
			suggestionList +
			'</div><div class="tm-ap-rp-foot"><button type="button" class="ws-btn tm-ap-cancel" data-ap-close="1">' +
			escapeHtml(tr('teams.cancel')) +
			'</button><button type="button" class="ws-btn tm-ap-send' +
			(modeVal.id === 'reject' ? ' tm-ap-send-rej' : '') +
			'" data-ap-send="' +
			modeVal.id +
			'" data-ap="' +
			escapeHtml(approval.approval_id) +
			'" data-ap-rev="' +
			escapeHtml(approval.team_rev) +
			'">' +
			iconSvg('send') +
			'<span>' +
			escapeHtml(tr(modeVal.send)) +
			'</span></button></div></div>'
		);
	}

	function approvalCardHtml(msg, uiObj) {
		uiObj = uiObj || APPROVAL_DRAFT;
		var approval = (msg.meta || {}).approval || {};
		var stateObj = approval.status || 'pending';
		var pendingVal = stateObj === 'pending';
		var open = pendingVal && uiObj.id && uiObj.id === approval.approval_id;
		var rowList = approvalRows(approval);
		var bodyEl = rowList.length
			? '<div class="tm-ap-rows">' +
				rowList
					.map(function (resp, idx) {
						return (
							'<div class="tm-ap-row' +
							(open && uiObj.quote === idx ? ' tm-ap-row-sel' : '') +
							'"><div class="tm-ap-row-b"><span class="tm-ap-k">' +
							escapeHtml(tr(resp[0])) +
							'</span><span class="tm-ap-v">' +
							escapeHtml(resp[1]).replace(/\n/g, '<br>') +
							'</span></div>' +
							(pendingVal
								? '<button type="button" class="tm-ap-q" data-ap-quote="' +
									idx +
									'" data-ap="' +
									escapeHtml(approval.approval_id) +
									'" aria-label="' +
									escapeHtml(tr('teams.ap.quote_row')) +
									'" title="' +
									escapeHtml(tr('teams.ap.quote_row')) +
									'">' +
									iconSvg('quote') +
									'</button>'
								: '') +
							'</div>'
						);
					})
					.join('') +
				'</div>'
			: '';
		bodyEl += approvalFoldMarkup(
			'list-todo',
			'teams.ap.calls',
			(approval.actions || []).map(function (item) {
				return (
					'<li><code>' +
					escapeHtml(item.call || item.label) +
					'</code>' +
					(item.job_wide ? ' · ' + escapeHtml(tr('teams.ap.job_wide')) : '') +
					(item.used ? ' · ' + escapeHtml(tr('teams.ap.used')) : '') +
					'</li>'
				);
			}),
		);
		bodyEl += approvalFoldMarkup(
			'file-text',
			'teams.ap.evidence',
			(approval.evidence || []).map(function (ev) {
				return '<li title="' + escapeHtml(ev) + '">' + escapeHtml(apShortRef(ev)) + '</li>';
			}),
		);
		// Plain question card: the (i) in the head explains what Approve means.
		var proseText = approval.kind === 'question';
		if (proseText) bodyEl = infoBlock(escapeHtml(tr('teams.ap.prose'))) + bodyEl;
		var footer;
		if (pendingVal) {
			footer =
				'<div class="tm-ap-acts"><button type="button" class="ws-btn tm-ap-ok" data-ap-decide="approve" data-ap="' +
				escapeHtml(approval.approval_id) +
				'" data-ap-rev="' +
				escapeHtml(approval.team_rev) +
				'">' +
				iconSvg('check') +
				'<span>' +
				escapeHtml(tr('teams.ap.approve')) +
				'</span></button><button type="button" class="ws-btn tm-ap-reply' +
				(open ? ' tm-ap-reply-on' : '') +
				'" data-ap-reply="' +
				escapeHtml(approval.approval_id) +
				'" aria-expanded="' +
				(open ? 'true' : 'false') +
				'">' +
				iconSvg('reply') +
				'<span>' +
				escapeHtml(tr('teams.ap.reply')) +
				'</span></button></div>' +
				(open ? approvalReplyMarkup(approval, rowList, uiObj) : '');
		} else {
			footer =
				'<div class="tm-ap-state tm-ap-' +
				escapeHtml(stateObj) +
				'">' +
				escapeHtml(tr(APPROVAL_STATE_KEYS[stateObj] || APPROVAL_STATE_KEYS.pending)) +
				(approval.decision_note ? ' · ' + escapeHtml(approval.decision_note) : '') +
				(approval.close_reason && stateObj !== 'consumed'
					? ' · ' + escapeHtml(approval.close_reason)
					: '') +
				'</div>' +
				(stateObj === 'approved'
					? '<div class="tm-actions"><button type="button" class="ws-btn" data-ap-decide="revoke" data-ap="' +
						escapeHtml(approval.approval_id) +
						'">' +
						escapeHtml(tr('teams.ap.revoke')) +
						'</button></div>'
					: '');
		}
		var headEl =
			'<div class="tm-ap-head"><span class="tm-ap-ico" aria-hidden="true">' +
			iconSvg('shield') +
			'</span><span>' +
			escapeHtml(tr('teams.ap.title')) +
			'</span>' +
			(pendingVal
				? '<span class="tm-ap-pill">' + escapeHtml(tr('teams.ap.pill_wait')) + '</span>'
				: '') +
			(pendingVal && approval.deadline_at
				? '<span class="tm-ap-due" title="' +
					escapeHtml(tr('teams.ap.deadline')) +
					': ' +
					escapeHtml(new Date(Number(approval.deadline_at) * 1000).toLocaleString()) +
					'">' +
					iconSvg('clock') +
					escapeHtml(apDueText(approval.deadline_at)) +
					'</span>'
				: '') +
			(proseText ? infoButton() : '') +
			'</div>';
		return (
			'<div class="tm-ap tm-ap-' +
			escapeHtml(stateObj) +
			'" data-mid="' +
			escapeHtml(msg.id) +
			'" data-ap-card="' +
			escapeHtml(approval.approval_id) +
			'" role="group" aria-label="' +
			escapeHtml(tr('teams.ap.title')) +
			'">' +
			headEl +
			(approval.title ? '<p class="tm-ap-title">' + escapeHtml(approval.title) + '</p>' : '') +
			bodyEl +
			footer +
			'</div>'
		);
	}

	// Team tab, kept to what an owner decides: members, goal, how much the coordinator decides alone, whether
	// outside actions need approval, name and status. Every handler stayed the same; the blocks only moved.
	function teamTabHtml(teamObj, agentList, uiObj) {
		uiObj = uiObj || {};
		var actCount = (teamObj.members || []).filter(function (msg) {
			return !msg.status || msg.status === 'active';
		}).length;
		return (
			'<section class="tm-sec"><div class="tm-qhead">' +
			escapeHtml(tr('teams.tab_members')) +
			' · ' +
			escapeHtml(tr('teams.head_people', { n: actCount })) +
			'</div>' +
			membersHtml(teamObj, agentList, uiObj.openMember) +
			'</section>' +
			mandateHtml(teamObj, uiObj.mandateEdit) +
			'<section class="tm-sec">' +
			levelsHtml(teamObj) +
			'</section>' +
			workModeHtml(teamObj) +
			'<section class="tm-sec"><div class="tm-qhead">' +
			escapeHtml(tr('teams.tab_team')) +
			'</div>' +
			'<label class="tm-rs tm-pin-row"><input type="checkbox" class="tm-pin-toggle"' +
			(teamObj.pinned_at ? ' checked' : '') +
			'><span>' +
			escapeHtml(tr('teams.pin_top')) +
			'</span></label>' +
			settingsFormHtml(teamObj) +
			'</section>' +
			// The advanced section (acceptance policy, usage, limits, detailed rights, reply log) is gone; the server
			// keeps automatic defaults and the three levels set the deputy's rights.
			dangerZoneHtml(teamObj)
		);
	}

	// Compact banners with a fix button: Resume when paused, Choose when there is no leader.
	function bannersHtml(teamObj, teamNameList) {
		var result = [];
		var byIdEl = function (textVal, button) {
			return (
				'<div class="tm-banner"><span>' +
				escapeHtml(textVal) +
				'</span>' +
				(button || '') +
				'</div>'
			);
		};
		if (teamObj.status === 'archived') result.push(byIdEl(tr('teams.archived_banner')));
		else if (teamObj.status === 'paused') {
			result.push(
				byIdEl(
					tr('teams.paused_banner'),
					'<button type="button" class="ws-btn" data-team-resume="1">' +
						escapeHtml(tr('teams.resume_team')) +
						'</button>',
				),
			);
		}
		if (!teamObj.leader_key) {
			result.push(
				byIdEl(
					tr('teams.no_leader'),
					'<button type="button" class="ws-btn" data-open-team="1">' +
						escapeHtml(tr('teams.pick')) +
						'</button>',
				),
			);
		}
		Object.keys(teamObj.busy || {}).forEach(function (key) {
			var otherVal = teamObj.busy[key];
			result.push(
				byIdEl(
					tr('teams.busy_elsewhere', {
						name: displayName(teamObj.members, key),
						team: (teamNameList || {})[otherVal] || otherVal,
					}),
				),
			);
		});
		return result.join('');
	}

	// Header job chip: "Needs you N" in warning colour when something waits on the owner, otherwise "Jobs N",
	// hidden when empty. Label and number are separate so narrow screens show icon plus number.
	function jobsChip(qv) {
		qv = qv || {};
		var isBlocked = (qv.blocked || []).length;
		var everything = (qv.running || []).length + (qv.waiting || []).length + isBlocked;
		if (!everything) return null;
		return isBlocked
			? { label: tr('teams.needs_you'), n: isBlocked, warn: true }
			: { label: tr('teams.tab_jobs'), n: everything, warn: false };
	}

	function jobsChipHtml(qv, open) {
		var ctr = jobsChip(qv);
		if (!ctr) return '';
		return (
			'<button type="button" class="tm-jobs-chip' +
			(ctr.warn ? ' tm-jobs-chip-warn' : '') +
			'" data-open-jobs="1" aria-expanded="' +
			(open ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(ctr.label + ' ' + ctr.n) +
			'">' +
			iconSvg('list-todo') +
			'<span class="tm-chip-label">' +
			escapeHtml(ctr.label) +
			'</span>' +
			'<span class="tm-chip-n">' +
			ctr.n +
			'</span></button>'
		);
	}

	// ---- browser-only part ---- A file opened from the chat covers the chat column (.tm-edit). Switching team
	// closes it first so the new team shows; closeNote saves pending edits.
	function closeFileDock() {
		var editorEl = typeof document !== 'undefined' ? document.getElementById('noteEditor') : null;
		if (!editorEl || !state || !state.el || !state.el.contains(editorEl)) return;
		if (typeof window.NaotaCloseNote === 'function') {
			try {
				window.NaotaCloseNote();
			} catch (ev) {}
		}
	}

	function currentBrain() {
		try {
			if (window.NaotaSessions && window.NaotaSessions.brain) return window.NaotaSessions.brain();
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (ev) {
			return 'brain';
		}
	}

	function qv(str) {
		return encodeURIComponent(str);
	}

	// A request made while a phone switches network or goes to the background can hang forever, leaving Send
	// disabled. Every request now aborts after this timeout and fails like a network error; a resend keeps its
	// client id, so nothing is posted twice.
	var REQUEST_TIMEOUT_MS = 30000;
	// JSON request scoped to the current brain. Resolves {code, j} (j is {} when the body is not JSON) and rejects
	// on network failure or timeout.
	function request(httpMethod, urlText, payload) {
		var init = { method: httpMethod, credentials: 'same-origin' };
		if (payload !== undefined) {
			init.headers = { 'Content-Type': 'application/json' };
			init.body = JSON.stringify(payload);
		}
		var watchdog = null;
		if (typeof AbortController !== 'undefined') {
			var aborter = new AbortController();
			init.signal = aborter.signal;
			watchdog = setTimeout(function () {
				aborter.abort();
			}, REQUEST_TIMEOUT_MS);
		}
		var joiner = urlText.indexOf('?') < 0 ? '?' : '&';
		var target = urlText + joiner + 'brain=' + qv(currentBrain());
		var settled = fetch(target, init).then(function (reply) {
			var parsed = reply.json().catch(function () {
				return null;
			});
			return parsed.then(function (bodyJson) {
				return { code: reply.status, j: bodyJson || {} };
			});
		});
		var stopWatchdog = function () {
			clearTimeout(watchdog);
		};
		return settled.then(
			function (outcome) {
				stopWatchdog();
				return outcome;
			},
			function (failure) {
				stopWatchdog();
				throw failure;
			},
		);
	}

	var state = null;

	function freshNow(node) {
		return {
			el: node,
			teams: [],
			next: null,
			activeId: '',
			team: null,
			queue: null,
			msgs: [],
			hasMore: false,
			agents: [],
			asJob: false,
			pending: null,
			tab: 'jobs',
			side: false,
			view: 'list',
			loaded: false,
			filterTask: '',
			taskTitles: {},
			teamNames: {},
			note: '',
			skipped: {},
			picker: null,
			draft: null,
			focusPicker: false,
			focusBack: null,
			searchOpen: false,
			searchResults: null,
			searchQuery: '',
			jumped: null,
			openMember: null,
			advOpen: false,
			turns: [],
			sideOpener: null,
			rowMenu: null,
			focusRowMenu: false,
			swallowClick: false,
			picked: [],
			retrying: {},
			pickSt: null,
			pickOpener: null,
			pickHost: null,
			roster: [],
			renaming: '',
			renamingHead: false,
			replyTo: null,
			plusOpen: false,
			dict: null,
			dictBase: '',
			dictState: 'idle',
			dictSend: false,
			atts: [],
			folder: null,
			repos: [],
			ghIcon: null,
			skills: null,
			skillsBrain: '',
			info: null,
			typing: [],
			pinned: [],
			pinsOpen: false,
			tagFilter: loadTagFilter(),
			autoOpened: false,
			unclamped: {},
			outbox: [],
			jobFold: {},
			finPage: 0,
			archPage: 0,
			archQuery: '',
			jobDetails: {},
			fullReport: {},
			atBtn: null,
			atObs: null,
			atSeen: null,
			atPend: [],
			olderBusy: null,
		};
	}

	function teamPath(pathText) {
		return '/teams/' + qv(state.activeId) + (pathText || '');
	}

	// Page-wide notice (visible even from the list view): text, optional Retry, close.
	function noteHtml(textVal, retryFn) {
		return (
			'<span class="tm-note-text">' +
			escapeHtml(textVal) +
			'</span>' +
			(retryFn
				? '<button type="button" class="ws-btn tm-note-retry">' +
					escapeHtml(tr('teams.retry_action')) +
					'</button>'
				: '') +
			'<button type="button" class="tm-note-close" aria-label="' +
			escapeHtml(tr('teams.close')) +
			'" title="' +
			escapeHtml(tr('teams.close')) +
			'">' +
			iconSvg('x') +
			'</button>'
		);
	}

	var noteDelay = null;
	// `retryFn` reruns the failed action. The notice hides after 8 s, or 15 s when it offers Retry.
	function showNote(textVal, retryFn) {
		state.note = textVal || '';
		state.noteRetry = state.note && typeof retryFn === 'function' ? retryFn : null;
		clearTimeout(noteDelay);
		var cnt = state.el.querySelector('.tm-note');
		if (!cnt) return;
		cnt.innerHTML = state.note ? noteHtml(state.note, !!state.noteRetry) : '';
		cnt.hidden = !state.note;
		if (state.note)
			noteDelay = setTimeout(
				function () {
					if (state && state.note === textVal) showNote('');
				},
				state.noteRetry ? 15000 : 8000,
			);
	}

	function showError(resp) {
		showNote(
			tr('teams.err', { e: (resp && resp.j && resp.j.error) || (resp && resp.code) || '?' }),
		);
	}

	function shellEl() {
		state.el.innerHTML =
			'<div class="tm-page" data-view="' +
			state.view +
			'" data-side="0">' +
			'<aside class="tm-list"><div class="tm-bar tm-list-bar"><strong class="tm-list-title">' +
			escapeHtml(tr('page.teams.label')) +
			'</strong>' +
			'<button type="button" class="ws-btn tm-new" title="' +
			escapeHtml(tr('teams.create')) +
			'">' +
			iconSvg('plus') +
			escapeHtml(tr('teams.create')) +
			'</button>' +
			'<button type="button" class="ws-btn tm-import" title="' +
			escapeHtml(tr('teams.import_title')) +
			'">' +
			iconSvg('upload-cloud') +
			escapeHtml(tr('teams.import')) +
			'</button></div>' +
			'<div class="cside-proj ws-nhom-bar tm-tagbar" hidden></div>' +
			'<div class="tm-teams"></div><button type="button" class="ws-btn tm-more-teams" hidden>' +
			escapeHtml(tr('teams.next_page')) +
			'</button></aside>' +
			'<section class="tm-chat"><div class="tm-bar tm-chat-head"></div><div class="tm-search" hidden></div>' +
			'<div class="tm-banners"></div>' +
			'<div class="tm-filterbar" hidden></div><div class="tm-pinbar" hidden></div><div class="tm-msgs" aria-live="polite"></div>' +
			'<div class="tm-jobs bg-strip" hidden></div><div class="tm-composer"></div>' +
			// Frame the file editor docks into when a file link in the chat is opened; it takes the whole chat column
			// while open (console.css .tm-chat.edit-on). console.js finds it by data-ne-host.
			'<div class="tm-edit" data-ne-host></div></section>' +
			// Notice area outside the chat column, because on a phone the chat is hidden while the list shows.
			'<aside class="tm-side" hidden></aside><div class="tm-scrim" hidden></div><div class="tm-note" role="status" aria-live="polite" hidden></div></div>';
	}

	function renderList() {
		var boxEl = state.el.querySelector('.tm-teams');
		var readMap = renameText(boxEl);
		// A tag filter no team carries any more falls back to All.
		if (
			state.tagFilter &&
			state.tagFilter !== TAG_NONE &&
			!allTags(state.teams).some(function (it) {
				return it.key === state.tagFilter;
			})
		) {
			applyTagFilter('');
		}
		var tbVal = state.el.querySelector('.tm-tagbar');
		// The bar only appears once some team has a tag or a filter is active.
		if (tbVal) {
			tbVal.innerHTML =
				allTags(state.teams).length || state.tagFilter
					? tagBarHtml(state.teams, state.tagFilter)
					: '';
			tbVal.hidden = !tbVal.innerHTML;
		}
		var shownList = filterTeams(state.teams, state.tagFilter);
		if (boxEl)
			boxEl.innerHTML =
				state.loaded || state.teams.length
					? state.tagFilter && !shownList.length
						? '<p class="tm-empty">' + escapeHtml(tr('teams.tags_none')) + '</p>'
						: teamListHtml(
								shownList,
								state.activeId,
								undefined,
								state.rowMenu,
								state.renaming,
								state.tagMenu,
							)
					: loadingMarkup('teams.loading_list');
		wireTagPicker(boxEl);
		if (state.renaming) focusRenameInput(boxEl, readMap);
		if (boxEl && state.rowMenu && state.focusRowMenu) {
			state.focusRowMenu = false;
			var listItem = boxEl.querySelector('.tm-row-menu [role="menuitem"]');
			if (listItem) listItem.focus();
		}
		var hasMore = state.el.querySelector('.tm-more-teams');
		if (hasMore) hasMore.hidden = !state.next;
		var barEl = state.el.querySelector('.tm-list-bar');
		// With no team yet the guide card already offers Create, so the top bar does not repeat it.
		if (barEl) barEl.classList.toggle('tm-list-bar-empty', state.loaded && !state.teams.length);
	}

	function renderPageBody() {
		var pageEl = state.el.querySelector('.tm-page');
		if (pageEl) pageEl.setAttribute('data-view', state.view);
	}

	function renderHeader() {
		var headEl = state.el.querySelector('.tm-chat-head');
		if (!headEl) return;
		var readMap = renameText(headEl);
		var goBack =
			'<button type="button" class="ws-btn tm-back" aria-label="' +
			escapeHtml(tr('teams.back')) +
			'" title="' +
			escapeHtml(tr('teams.back')) +
			'">' +
			iconSvg('chevron-left') +
			'</button>';
		if (!state.team) {
			headEl.innerHTML = '';
			headEl.hidden = true;
		} else {
			var tm = state.team;
			var leaderMember = headLine(tm);
			headEl.hidden = false;
			// The name is a button that renames the team in place.
			var titleText = state.renamingHead
				? '<div class="tm-title">' + renameInputMarkup(tm) + '</div>'
				: '<button type="button" class="tm-title tm-title-btn" data-rename-head="1" title="' +
					escapeHtml(tr('teams.rename_head')) +
					'">' +
					'<strong>' +
					escapeHtml(tm.name) +
					'</strong><span class="tm-sub">' +
					escapeHtml(leaderMember) +
					'</span></button>';
			// The team picture opens the info panel (members, files, links, working folder).
			headEl.innerHTML =
				goBack +
				'<button type="button" class="tm-ava-btn" data-team-info="1" aria-label="' +
				escapeHtml(tr('teams.info_open')) +
				'" title="' +
				escapeHtml(tr('teams.info_open')) +
				'">' +
				teamAvatarHtml(tm, 36) +
				'</button>' +
				titleText +
				jobsChipHtml(state.queue, state.side && state.tab === 'jobs') +
				'<button type="button" class="ws-btn tm-icon tm-search-btn" aria-label="' +
				escapeHtml(tr('teams.search')) +
				'" title="' +
				escapeHtml(tr('teams.search')) +
				'"' +
				(state.searchOpen ? ' aria-expanded="true"' : ' aria-expanded="false"') +
				'>' +
				iconSvg('search') +
				'</button>' +
				'<button type="button" class="ws-btn tm-icon tm-gear" aria-expanded="' +
				(state.side && state.tab === 'team' ? 'true' : 'false') +
				'" aria-label="' +
				escapeHtml(tr('teams.settings_btn')) +
				'" title="' +
				escapeHtml(tr('teams.settings_btn')) +
				'">' +
				iconSvg('settings') +
				'</button>';
		}
		if (state.renamingHead) focusRenameInput(headEl, readMap);
		renderSearch();
		var other = state.el.querySelector('.tm-banners');
		if (other) other.innerHTML = state.team ? bannersHtml(state.team, state.teamNames) : '';
		renderFilterbar();
	}

	// Search bar and results below the header, in their own area that new messages do not redraw.
	function renderSearch() {
		var barEl = state.el.querySelector('.tm-search');
		if (!barEl) return;
		barEl.hidden = !state.searchOpen || !state.team;
		if (barEl.hidden) {
			barEl.innerHTML = '';
			return;
		}
		if (!barEl.querySelector('.tm-search-input')) {
			barEl.innerHTML =
				'<div class="tm-search-row"><input type="search" class="tm-search-input" maxlength="100" placeholder="' +
				escapeHtml(tr('teams.search_ph')) +
				'" aria-label="' +
				escapeHtml(tr('teams.search')) +
				'">' +
				'<button type="button" class="ws-btn tm-search-go">' +
				escapeHtml(tr('teams.search')) +
				'</button></div>' +
				'<div class="tm-search-list" role="list"></div>';
		}
		var listEl = barEl.querySelector('.tm-search-list');
		if (listEl)
			listEl.innerHTML = searchResultsHtml(
				state.searchResults,
				state.team ? authorSet(state.team) : [],
				state.searchQuery,
			);
	}

	// Filter bar while the chat shows a single job: one line with the trimmed job name, an icon opening its
	// acceptance and usage panel (folded), and an X to show all messages again.
	function filterbarHtml(titleText, qualityInfo, open) {
		var usageObj = tr('teams.quality.task_usage'),
			everything = tr('teams.filter_clear');
		return (
			'<span class="tm-fb-ic" aria-hidden="true">' +
			iconSvg('message-circle') +
			'</span>' +
			'<span class="tm-fb-text" title="' +
			escapeHtml(tr('teams.filter_on', { title: titleText })) +
			'">' +
			escapeHtml(tr('teams.filter_short', { title: titleText })) +
			'</span>' +
			(qualityInfo
				? '<button type="button" class="tm-jb-ic tm-fb-q" data-fb-quality="1" aria-expanded="' +
					(open ? 'true' : 'false') +
					'" aria-label="' +
					escapeHtml(usageObj) +
					'" title="' +
					escapeHtml(usageObj) +
					'">' +
					iconSvg('chart-column') +
					'</button>'
				: '') +
			'<button type="button" class="tm-jb-ic tm-filter-clear" aria-label="' +
			escapeHtml(everything) +
			'" title="' +
			escapeHtml(everything) +
			'">' +
			iconSvg('x') +
			'</button>' +
			(qualityInfo && open
				? '<div class="tm-fb-panel">' +
					qualityInfo.replace(
						'<details class="tm-task-quality">',
						'<details class="tm-task-quality" open>',
					) +
					'</div>'
				: '')
		);
	}

	function renderFilterbar() {
		var barEl = state.el.querySelector('.tm-filterbar');
		if (!barEl) return;
		barEl.hidden = !state.filterTask || !state.team;
		if (barEl.hidden) {
			state.fbQuality = false;
			barEl.innerHTML = '';
			return;
		}
		var qualityInfo =
			state.taskDetail && state.taskDetail.task && state.taskDetail.task.id === state.filterTask
				? taskQualityHtml(state.taskDetail)
				: '';
		barEl.innerHTML = filterbarHtml(
			state.taskTitles[state.filterTask] || state.filterTask,
			qualityInfo,
			!!state.fbQuality,
		);
	}

	function doSearch() {
		var field = state.el.querySelector('.tm-search-input');
		var quoteItem = field ? field.value.trim() : '';
		if (quoteItem.length < 2) {
			showNote(tr('teams.search_short'));
			return;
		}
		state.searchQuery = quoteItem;
		var teamAtStart = state.activeId;
		request('GET', teamPath('/search?q=' + qv(quoteItem))).then(function (resp) {
			if (state.activeId !== teamAtStart) return;
			if (resp.code !== 200) return showError(resp);
			state.searchResults = resp.j.results || [];
			renderSearch();
		});
	}

	// Jump to an older message: load the page that ends at it, highlight it, and offer a way back to the
	// latest.
	function scrollToMsg(msgId, tsVal) {
		state.filterTask = '';
		var teamAtStart = state.activeId;
		return request(
			'GET',
			teamPath('/messages?before_ts=' + qv(tsVal) + '&before_id=' + qv(Number(msgId) + 1)),
		).then(function (resp) {
			if (state.activeId !== teamAtStart) return;
			if (resp.code !== 200) return showError(resp);
			state.msgs = resp.j.messages || [];
			state.hasMore = !!resp.j.has_more;
			state.jumped = Number(msgId);
			renderHeader();
			renderMessages(false);
			var match = state.el.querySelector('[data-mid="' + Number(msgId) + '"]');
			if (match && match.scrollIntoView) match.scrollIntoView({ block: 'center' });
		});
	}

	// Active members plus every author in the book (departed too), for places that only need a name.
	function authorSet(teamObj) {
		var result = (teamObj.members || []).slice();
		Object.keys(teamObj.authors || {}).forEach(function (key) {
			if (!findMember(result, key))
				result.push(Object.assign({ agent_key: key }, teamObj.authors[key]));
		});
		return result;
	}

	function context(lastAgentName) {
		var idIndex = {};
		(state.msgs || []).forEach(function (msg) {
			idIndex[Number(msg.id)] = msg;
		});
		return {
			members: state.team ? state.team.members : [],
			authors: state.team ? state.team.authors : null,
			byId: idIndex,
			leaderKey: state.team && state.team.leader_key,
			taskTitles: state.taskTitles,
			picker: state.picker,
			jumped: state.jumped,
			retrying: state.retrying,
			lastAgent: lastAgentName,
			unclamped: state.unclamped,
		};
	}

	// A redraw must not wipe a half-typed name: read the box first, then restore text and caret.
	function renameText(rootEl) {
		var field = rootEl && rootEl.querySelector('.tm-rename-input');
		return field ? { v: field.value, a: field.selectionStart, b: field.selectionEnd } : null;
	}
	function focusRenameInput(rootEl, draftText) {
		var field = rootEl && rootEl.querySelector('.tm-rename-input');
		if (!field) return;
		if (draftText) field.value = draftText.v;
		if (field === document.activeElement) return;
		try {
			field.focus();
			if (draftText && draftText.a != null) field.setSelectionRange(draftText.a, draftText.b);
			else field.setSelectionRange(field.value.length, field.value.length);
		} catch (ev) {}
	}

	// Saves a pin toggle: disabled while saving, `isDone` on success; on a non-200 or network error the toggle
	// reverts, re-enables and `hasFailed` is called (with `network` set for network errors).
	function savePin(boxEl, postFn, isDone, hasFailed) {
		var wanted = !!boxEl.checked;
		boxEl.disabled = true;
		var undoFn = function (resp) {
			boxEl.checked = !wanted;
			boxEl.disabled = false;
			hasFailed(resp);
		};
		return Promise.resolve()
			.then(function () {
				return postFn(wanted);
			})
			.then(
				function (resp) {
					if (!resp || resp.code !== 200) return undoFn(resp || { code: 0, j: {} });
					boxEl.disabled = false;
					isDone(resp);
				},
				function (errObj) {
					undoFn({
						code: 0,
						j: {},
						network: true,
						error: String((errObj && errObj.message) || errObj),
					});
				},
			);
	}

	// ---- keyed message list ---- Rebuilding the whole list on every event used to lose selections, open "Show
	// more", loaded images, half-filled card fields and a bubble mid-swipe. The list is now keyed items ({key,
	// html}); unchanged items keep their nodes, changed ones are swapped in place, new ones inserted, removed
	// ones dropped. Pass previous = null for a full rebuild (first draw, team switch). build(html) turns markup
	// into nodes. Returns the items with their nodes for the next call. Uses only basic DOM calls so node tests
	// can run it.
	function listSync(boxEl, itemList, previous, build) {
		var isUsable =
			!!previous &&
			previous.every(function (entryItem) {
				return entryItem.nodes.every(function (cnt) {
					return cnt.parentNode === boxEl;
				});
			});
		var kept =
			boxEl.lastChild &&
			boxEl.lastChild.classList &&
			boxEl.lastChild.classList.contains('nt-new-msg')
				? boxEl.lastChild
				: null;
		// The "@" button must stay the list's first child so its sticky top position works.
		var leaderMember =
			boxEl.firstChild &&
			boxEl.firstChild.classList &&
			boxEl.firstChild.classList.contains('tm-at-jump')
				? boxEl.firstChild
				: null;
		if (!isUsable) {
			while (boxEl.firstChild) boxEl.removeChild(boxEl.firstChild);
			if (leaderMember) boxEl.appendChild(leaderMember);
			itemList.forEach(function (entryItem) {
				entryItem.nodes = build(entryItem.html);
				entryItem.nodes.forEach(function (cnt) {
					boxEl.appendChild(cnt);
				});
			});
			if (kept) boxEl.appendChild(kept);
			return itemList;
		}
		var oldVal = {},
			wanted = {};
		previous.forEach(function (entryItem) {
			oldVal[entryItem.key] = entryItem;
		});
		itemList.forEach(function (entryItem) {
			wanted[entryItem.key] = true;
		});
		previous.forEach(function (entryItem) {
			if (!wanted[entryItem.key])
				entryItem.nodes.forEach(function (cnt) {
					boxEl.removeChild(cnt);
				});
		});
		var caretPos = leaderMember ? leaderMember.nextSibling : boxEl.firstChild;
		itemList.forEach(function (entryItem) {
			var wasVal = oldVal[entryItem.key];
			if (wasVal && wasVal.html === entryItem.html) {
				entryItem.nodes = wasVal.nodes;
				if (!entryItem.nodes.length) return;
				if (entryItem.nodes[0] === caretPos)
					caretPos = entryItem.nodes[entryItem.nodes.length - 1].nextSibling;
				else
					entryItem.nodes.forEach(function (cnt) {
						boxEl.insertBefore(cnt, caretPos);
					});
				return;
			}
			if (wasVal && wasVal.nodes.length && wasVal.nodes[0] === caretPos)
				caretPos = wasVal.nodes[wasVal.nodes.length - 1].nextSibling;
			entryItem.nodes = build(entryItem.html);
			entryItem.nodes.forEach(function (cnt) {
				boxEl.insertBefore(cnt, caretPos);
			});
			if (wasVal)
				wasVal.nodes.forEach(function (cnt) {
					if (cnt.parentNode === boxEl) boxEl.removeChild(cnt);
				});
		});
		return itemList;
	}

	// Small loading line with spinner (.pg-loading), as on the Partners page.
	function loadingMarkup(keyName) {
		return (
			'<div class="pg-loading" role="status" aria-live="polite">' +
			escapeHtml(tr(keyName)) +
			'</div>'
		);
	}

	function nodesFromHtml(htmlText) {
		if (!htmlText) return [];
		var tm = document.createElement('template');
		tm.innerHTML = htmlText;
		return Array.prototype.slice.call(tm.content.childNodes);
	}

	// Keyed parts for the open team: bars first, then each message with its reply status rows. The
	// latest-assistant mark is applied to nodes in renderMessages rather than baked into HTML, otherwise every
	// new answer would replace the previous answer's nodes and lose a selection.
	function listEntries() {
		var listEl = state.msgs.filter(function (msg) {
			return !state.skipped[msg.id];
		});
		var ctr = context(null);
		var itemList = [
			{
				key: 'jumped',
				html:
					state.jumped !== null && state.jumped !== undefined
						? '<div class="tm-jumped">' +
							escapeHtml(tr('teams.search_viewing')) +
							' <button type="button" class="ws-btn tm-jump-back">' +
							iconSvg('chevrons-down') +
							escapeHtml(tr('teams.search_back')) +
							'</button></div>'
						: '',
			},
			// Both labels live in the button and the list's tm-older-busy class picks one, because a reused node would
			// keep a label written into it.
			{
				key: 'older',
				html: state.hasMore
					? '<button type="button" class="ws-btn tm-older"><span class="tm-older-idle">' +
						escapeHtml(tr('teams.older')) +
						'</span><span class="tm-older-wait">' +
						escapeHtml(tr('teams.older_loading')) +
						'</span></button>'
					: '',
			},
			// Messages not loaded yet: say that instead of "no messages".
			{
				key: 'empty',
				html:
					!listEl.length && !state.hasMore
						? state.msgsFor !== state.activeId
							? loadingMarkup('teams.loading_chat')
							: '<div class="tm-empty tm-empty-chat">' +
								escapeHtml(tr(state.filterTask ? 'teams.chat_empty_job' : 'teams.chat_empty')) +
								'</div>'
						: '',
			},
		];
		listEl.forEach(function (msg) {
			var msgItem = msg;
			if (state.skipped['p' + msg.id] && msg.meta && msg.meta.proposal)
				msgItem = Object.assign({}, msg, { meta: Object.assign({}, msg.meta, { proposal: null }) });
			var markup = messageHtml(msgItem, ctr);
			// Reply status rows get their own key so a status change leaves the bubble untouched.
			var rsVal = msgItem.author_kind === 'owner' ? replyStatusHtml(msgItem, ctr) : '';
			if (rsVal && markup.slice(-rsVal.length) === rsVal) {
				itemList.push({ key: 'm' + msg.id, html: markup.slice(0, markup.length - rsVal.length) });
				itemList.push({ key: 'r' + msg.id, html: rsVal });
			} else itemList.push({ key: 'm' + msg.id, html: markup });
		});
		// Owner messages still being sent, at the bottom; the server copy replaces them.
		pendingRows().forEach(function (part) {
			itemList.push({ key: 'p' + part.cid, html: pendingHtml(part) });
		});
		return { items: itemList, list: listEl };
	}

	// ---- "@" jump button ---- Read state is stored per team on this device so reopening does not recount.
	var AT_SEEN_STORE = 'naota.teams.atSeen';
	function loadAtSeen(teamIdent) {
		try {
			var everything = JSON.parse(localStorage.getItem(AT_SEEN_STORE) || '{}') || {},
				result = {};
			(everything[teamIdent] || []).forEach(function (ident) {
				result[ident] = true;
			});
			return result;
		} catch (ev) {
			return {};
		}
	}
	function readAtSeenMap() {
		var ident = state.team && state.team.team_id;
		if (!ident) return {};
		if (!state.atSeen || state.atSeen.team !== ident)
			state.atSeen = { team: ident, ids: loadAtSeen(ident) };
		return state.atSeen.ids;
	}
	function markAtRead(msgId) {
		var seenMap = readAtSeenMap();
		if (!state.atSeen || seenMap[msgId]) return false;
		seenMap[msgId] = true;
		try {
			var everything = JSON.parse(localStorage.getItem(AT_SEEN_STORE) || '{}') || {};
			everything[state.atSeen.team] = Object.keys(seenMap)
				.map(Number)
				.sort(function (item, other) {
					return item - other;
				})
				.slice(-200);
			localStorage.setItem(AT_SEEN_STORE, JSON.stringify(everything));
		} catch (ev) {}
		return true;
	}
	// A message calling the owner counts as read once half of it (or half the viewport for a long one) is
	// visible.
	function handleAtSeen(entryList) {
		var didChange = false;
		entryList.forEach(function (english) {
			if (!english.isIntersecting) return;
			var isTall =
				english.rootBounds && english.intersectionRect.height >= english.rootBounds.height * 0.5;
			if (english.intersectionRatio < 0.5 && !isTall) return;
			if (markAtRead(Number(english.target.getAttribute('data-mid')))) didChange = true;
			if (state.atObs) state.atObs.unobserve(english.target);
		});
		if (didChange) refreshAtJump(false);
	}
	// `watchFn` is set after a redraw, when the nodes to observe are new.
	function refreshAtJump(watchFn) {
		var button = state.atBtn,
			boxEl = state.el.querySelector('.tm-msgs');
		if (!button || !boxEl) return;
		var ioObserver = typeof IntersectionObserver !== 'undefined' ? IntersectionObserver : null;
		var askList =
			state.team && ioObserver
				? Array.prototype.map.call(
						boxEl.querySelectorAll('.tm-msg-asks[data-mid]'),
						function (node) {
							var ident = Number(node.getAttribute('data-mid')),
								msg = findMsg(ident);
							return { id: ident, ts: msg ? msg.ts : 0, el: node };
						},
					)
				: [];
		var pendingList = (state.atPend = atPending(askList, ownerSaidAt(state.msgs), readAtSeenMap()));
		// Rewrite the button only when its count changes.
		if (button.getAttribute('data-n') !== String(pendingList.length)) {
			button.setAttribute('data-n', String(pendingList.length));
			button.innerHTML = atJumpHtml(pendingList.length);
			var labelText = tr('teams.at_jump', { n: pendingList.length });
			button.title = labelText;
			button.setAttribute('aria-label', labelText);
			button.classList.toggle('show', pendingList.length > 0);
		}
		if (!watchFn || !ioObserver) return;
		if (!state.atObs || state.atObs.root !== boxEl)
			state.atObs = new ioObserver(handleAtSeen, {
				root: boxEl,
				threshold: [0, 0.1, 0.25, 0.5, 0.75, 1],
			});
		state.atObs.disconnect();
		askList.forEach(function (item) {
			if (pendingList.indexOf(item.id) >= 0) state.atObs.observe(item.el);
		});
	}
	// Each press brings the oldest waiting message to the middle and flashes it.
	function jumpBtn() {
		var boxEl = state.el.querySelector('.tm-msgs'),
			ident = (state.atPend || [])[0];
		var node =
			ident != null && boxEl ? boxEl.querySelector('.tm-msg[data-mid="' + ident + '"]') : null;
		if (!node) return refreshAtJump(true);
		if (state.scroll) state.scroll.setStuck(false);
		if (node.scrollIntoView) node.scrollIntoView({ block: 'center', behavior: 'smooth' });
		node.classList.add('tm-msg-flash');
		setTimeout(function () {
			node.classList.remove('tm-msg-flash');
		}, 1600);
		markAtRead(ident);
		refreshAtJump(false);
	}

	function renderMessages(stickToBottom) {
		var boxEl = state.el.querySelector('.tm-msgs');
		if (!boxEl) return;
		renderPins();
		renderJobs();
		// pulse-seen.js reads the open team id from here to report seen assistant messages.
		if (state.team) boxEl.setAttribute('data-seen-team', state.team.team_id);
		else boxEl.removeAttribute('data-seen-team');
		if (!state.team) {
			state.listCache = null;
			// While a team or the list is still loading show "Loading", not "pick a team".
			boxEl.innerHTML =
				state.activeId || !state.loaded
					? loadingMarkup(state.activeId ? 'teams.loading_chat' : 'teams.loading_list')
					: state.teams.length
						? '<div class="tm-empty tm-empty-chat">' + escapeHtml(tr('teams.pick_team')) + '</div>'
						: '';
			return;
		}
		var made = listEntries();
		var previous =
			state.listCache &&
			state.listCache.team === state.team.team_id &&
			state.listCache.box === boxEl
				? state.listCache.items
				: null;
		// Alpine scans every added node for x- directives; message nodes have none. As in app.js chatAppend, flag
		// the list and run the sync inside Alpine.mutateDom.
		boxEl._x_ignoreMutationObserver = true;
		var alpine = typeof window !== 'undefined' && window.Alpine;
		var syncFn = function () {
			return listSync(boxEl, made.items, previous, nodesFromHtml);
		};
		state.listCache = {
			team: state.team.team_id,
			box: boxEl,
			items: alpine && typeof alpine.mutateDom === 'function' ? alpine.mutateDom(syncFn) : syncFn(),
		};
		// The newest assistant message keeps its Like visible; older ones show it on hover.
		var lastAgentName = null;
		for (var lineIdx = made.list.length - 1; lineIdx >= 0; lineIdx--)
			if (made.list[lineIdx].author_kind === 'agent') {
				lastAgentName = made.list[lineIdx].id;
				break;
			}
		Array.prototype.forEach.call(boxEl.querySelectorAll('.tm-rx.is-last'), function (it) {
			it.classList.remove('is-last');
		});
		var lastPattern =
			lastAgentName !== null
				? boxEl.querySelector('.tm-msg[data-mid="' + lastAgentName + '"] .tm-rx')
				: null;
		if (lastPattern) lastPattern.classList.add('is-last');
		// chat-scroll.js's jump-to-latest button must stay the last child so it sticks to the bottom.
		if (state.scroll) {
			if (boxEl.lastChild !== state.scroll.button) boxEl.appendChild(state.scroll.button);
			state.scroll.update();
		}
		// The "@" button stays the first child, sticky at the top right, because what it leads to is above.
		if (state.atBtn) {
			if (boxEl.firstChild !== state.atBtn) boxEl.insertBefore(state.atBtn, boxEl.firstChild);
			refreshAtJump(true);
		}
		runReveal(boxEl);
		// A panel marked open that was not rendered (message changed or pinned) is closed, otherwise new messages
		// would stop auto-scrolling.
		if (state.picker !== null && !boxEl.querySelector('[data-panel="' + state.picker + '"]'))
			state.picker = null;
		// Stick to the latest message: `stickToBottom` (team opened, own message sent) jumps there; otherwise
		// follow only when already at the end, and hold while the pointer is on message buttons.
		if (state.picker === null) {
			if (stickToBottom) scrollToLatest(true);
			else if (!state.scroll || state.scroll.stuck()) scrollToLatest(false);
		}
		// Keep what was typed in an approval reply box across redraws.
		if (APPROVAL_DRAFT.id) restoreApprovalDraft(false);
		if (state.focusPicker) {
			// Focus the first button of an opened picker so keyboard and screen readers land in it and Escape closes
			// it.
			state.focusPicker = false;
			var firstEl =
				boxEl.querySelector('.tm-sheet .tm-rx-pick') || boxEl.querySelector('.tm-sheet button');
			if (firstEl) firstEl.focus();
		}
		if (state.focusBack !== null && state.focusBack !== undefined) {
			var goBack =
				boxEl.querySelector('.tm-rx-btn[data-rx-toggle="' + state.focusBack + '"]') ||
				boxEl.querySelector('.tm-hact[data-reply="' + state.focusBack + '"]');
			state.focusBack = null;
			if (goBack) goBack.focus();
		}
	}

	// Scroll to the latest message via chat-scroll.js (plain jump if absent). Unforced: only when at the end;
	// otherwise the button turns into "New messages".
	function scrollToLatest(forced) {
		var boxEl = state.el && state.el.querySelector('.tm-msgs');
		if (!boxEl) return;
		if (state.scroll) state.scroll.toBottom(forced);
		else boxEl.scrollTop = boxEl.scrollHeight;
	}

	function renderJobs() {
		var barEl = state.el.querySelector('.tm-jobs');
		if (!barEl) return;
		// Newest owner message seen in this team; while one job is filtered, an owner message in the full chat
		// still counts.
		var seenTime = (state.seenAt = Math.max(state.seenAt || 0, ownerSaidAt(state.msgs)));
		var stateObj = state.team ? stripState(state.queue, seenTime) : { tone: '' };
		if (!stateObj.tone) state.stripOpen = false;
		var markup = stateObj.tone
			? jobStripHtml(state.queue, state.team.members, { seenAt: seenTime, open: state.stripOpen })
			: '';
		barEl.hidden = !markup;
		barEl.className =
			'tm-jobs bg-strip' +
			(stateObj.tone ? ' bg-' + (stateObj.tone === 'ask' ? 'stall' : 'run') : '');
		if (barEl.innerHTML !== markup) barEl.innerHTML = markup;
	}

	function applyStrip(open) {
		if (!state || !!state.stripOpen === !!open) return;
		state.stripOpen = !!open;
		renderJobs();
	}

	function renderComposer() {
		var boxEl = state.el.querySelector('.tm-composer');
		if (!boxEl) return;
		boxEl.hidden = !state.team;
		if (boxEl.hidden) {
			boxEl.innerHTML = '';
			return;
		}
		var oldVal = boxEl.querySelector('.tm-input');
		var draftText = state.pending
			? state.pending.typed || state.pending.text
			: oldVal
				? oldVal.value
				: '';
		var isOff = state.team.status === 'archived';
		boxEl.innerHTML =
			'<div class="tm-typing" role="status" aria-live="polite" hidden></div>' +
			'<div class="tm-sug" role="listbox" id="tm-sug" aria-label="' +
			escapeHtml(tr('teams.mention_list')) +
			'" hidden></div>' +
			composerTopMarkup() +
			'<div class="tm-calls" hidden></div><div class="tm-hint" hidden></div>' +
			plusMenuMarkup(isOff) +
			'<div class="tm-row"><button type="button" class="tm-plus" aria-haspopup="menu" aria-expanded="' +
			(state.plusOpen ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(tr('teams.plus')) +
			'" title="' +
			escapeHtml(tr('teams.plus')) +
			'"' +
			(isOff ? ' disabled' : '') +
			'>' +
			iconSvg('plus') +
			'</button>' +
			'<textarea class="tm-input" rows="1" aria-autocomplete="list" aria-controls="tm-sug" placeholder="' +
			escapeHtml(tr(state.asJob ? 'teams.placeholder_job' : 'teams.placeholder')) +
			'"' +
			(isOff ? ' disabled' : '') +
			'>' +
			escapeHtml(draftText) +
			'</textarea>' +
			'<button type="button" class="tm-mic' +
			(state.dictState !== 'idle' ? ' is-rec' : '') +
			'" aria-pressed="' +
			(state.dictState === 'listening' ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(tr(state.dictState === 'idle' ? 'teams.mic' : 'teams.mic_stop')) +
			'" title="' +
			escapeHtml(tr(state.dictState === 'idle' ? 'teams.mic' : 'teams.mic_stop')) +
			'"' +
			(isOff ? ' disabled' : '') +
			'>' +
			iconSvg(state.dictState === 'idle' ? 'mic' : 'square') +
			'</button>' +
			'<button type="button" class="tm-send" aria-label="' +
			escapeHtml(tr('teams.send')) +
			'" title="' +
			escapeHtml(tr('teams.send')) +
			'">' +
			iconSvg('send') +
			'</button></div>';
		autoGrow(boxEl.querySelector('.tm-input'));
		renderHint();
		renderTyping();
		if (state.plusOpen) positionPlusMenu(boxEl);
		if (suggestTeams) suggestTeams.refresh();
		if (state.focusComposer && !isOff) {
			state.focusComposer = false;
			var field = boxEl.querySelector('.tm-input');
			if (field) {
				try {
					field.focus();
				} catch (ev) {}
			}
		}
	}

	// Bars above the input: the message being replied to, and the "becomes a job" notice.
	function composerTopMarkup() {
		var markup = '';
		if (state.replyTo) {
			markup +=
				'<div class="tm-replying"><span class="tm-replying-ico" aria-hidden="true">' +
				iconSvg('quote') +
				'</span><div class="tm-replying-main"><b>' +
				escapeHtml(tr('teams.replying', { name: state.replyTo.who })) +
				'</b><span class="tm-replying-text">' +
				escapeHtml(state.replyTo.preview) +
				'</span></div><button type="button" class="tm-bar-x" data-reply-cancel="1" aria-label="' +
				escapeHtml(tr('teams.reply_cancel')) +
				'" title="' +
				escapeHtml(tr('teams.reply_cancel')) +
				'">' +
				iconSvg('x') +
				'</button></div>';
		}
		markup += chipMarkup();
		if (state.asJob) {
			markup +=
				'<div class="tm-jobmode">' +
				iconSvg('list-todo') +
				'<span class="tm-replying-main">' +
				escapeHtml(tr('teams.as_job_on')) +
				'</span><button type="button" class="tm-bar-x tm-asjob" aria-label="' +
				escapeHtml(tr('teams.as_job_off')) +
				'" title="' +
				escapeHtml(tr('teams.as_job_off')) +
				'">' +
				iconSvg('x') +
				'</button></div>';
		}
		return markup;
	}

	// Composer "+" menu: Assign as job, Mention, Search, room for more without widening the row. GitHub logo
	// shared with github-connect.js; a branch icon when that file is absent.
	function githubLogo() {
		var GITHUB = typeof window !== 'undefined' && window.NaotaGithubRepos;
		return GITHUB && GITHUB.logo ? GITHUB.logo : iconSvg('git-branch');
	}

	// The + menu and its panels sit right above the + button, not above the whole composer, which can grow
	// tall.
	function positionPlusMenu(boxEl) {
		var menuEl = boxEl.querySelector('.tm-plus-menu'),
			progressBar = boxEl.querySelector('.tm-plus');
		if (!menuEl || !progressBar || progressBar.offsetParent !== boxEl) return;
		menuEl.style.bottom = Math.max(0, boxEl.clientHeight - progressBar.offsetTop + 6) + 'px';
	}
	function positionAbovePlus(popEl, composerEl) {
		var resp = composerEl.getBoundingClientRect(),
			progressBar = composerEl.querySelector('.tm-plus');
		var topVal =
			progressBar && progressBar.offsetParent ? progressBar.getBoundingClientRect().top : resp.top;
		popEl.style.left = Math.max(8, resp.left + 8) + 'px';
		popEl.style.bottom = Math.max(8, window.innerHeight - topVal + 6) + 'px';
	}

	function plusMenuMarkup(isOff) {
		if (!state.plusOpen || isOff) return '';
		// `iconName` is a name, or ready markup when it starts with "<".
		var listItem = function (attrText, iconName, labelText, isChecked) {
			return (
				'<button type="button" ' +
				attrText +
				'>' +
				(iconName.charAt(0) === '<' ? iconName : iconSvg(iconName)) +
				'<span>' +
				escapeHtml(labelText) +
				'</span>' +
				(isChecked ? '<span class="tm-plus-on">' + iconSvg('check') + '</span>' : '') +
				'</button>'
			);
		};
		return (
			'<div class="tm-plus-menu" role="menu" aria-label="' +
			escapeHtml(tr('teams.plus')) +
			'">' +
			listItem('role="menuitem" data-plus-attach="1"', 'paperclip', tr('teams.attach')) +
			listItem('role="menuitem" data-plus-folder="1"', 'folder', tr('cp.pin_folder')) +
			listItem('role="menuitem" data-plus-github="1"', githubLogo(), tr('gh.menu')) +
			listItem(
				'role="menuitemcheckbox" aria-checked="' +
					(state.asJob ? 'true' : 'false') +
					'" class="tm-asjob" title="' +
					escapeHtml(tr('teams.as_job_title')) +
					'"',
				'list-todo',
				tr('teams.as_job'),
				state.asJob,
			) +
			listItem('role="menuitem" data-insert-at="1"', 'at-sign', tr('teams.mention_insert')) +
			listItem('role="menuitem" data-plus-search="1"', 'search', tr('teams.search')) +
			'</div>'
		);
	}

	function setPlusMenu(open) {
		if (state.plusOpen === open) return;
		state.plusOpen = open;
		renderComposer();
		if (open) {
			var firstEl = state.el.querySelector('.tm-plus-menu button');
			if (firstEl) firstEl.focus();
		}
	}

	// ---- dictation into the input (dictate.js) ---- Recent messages of the open team, used to polish the
	// dictated sentence.
	function dictationContext() {
		var DICTATE = typeof window !== 'undefined' && window.NaotaDictate;
		var boxEl = state.el && state.el.querySelector('.tm-msgs');
		return DICTATE && DICTATE.recentMessages
			? DICTATE.recentMessages(boxEl, '.tm-msg .tm-text', 4)
			: [];
	}

	function switchMic() {
		var DICTATE = typeof window !== 'undefined' && window.NaotaDictate;
		if (!DICTATE) {
			showNote(tr('teams.mic_unsupported'));
			return;
		}
		if (state.dict && state.dict.active()) {
			state.dict.stop();
			return;
		}
		if (state.dictState === 'transcribing') return;
		var inputEl = state.el.querySelector('.tm-input');
		state.dictBase = inputEl ? inputEl.value : '';
		state.dictSend = false;
		var teamAtStart = state.activeId,
			wasHeard = '';
		// Desktop shows words live in the box; phones wait for the end. The main brain then rewrites the sentence
		// in context and that text lands (or is sent, see composer-dictate.js).
		var liveEl = !(DICTATE.isPhoneUA && DICTATE.isPhoneUA());
		state.dict = DICTATE.create({
			context: dictationContext,
			onText: function (textVal, finalText) {
				wasHeard = String(textVal || '');
				if (
					finalText ||
					!liveEl ||
					state.dictState !== 'listening' ||
					state.activeId !== teamAtStart
				)
					return;
				var boxEl = state.el.querySelector('.tm-input');
				if (boxEl) {
					boxEl.value = DICTATE.joinText(state.dictBase, wasHeard);
					autoGrow(boxEl);
					boxEl.scrollTop = boxEl.scrollHeight;
				}
			},
			onState: function (stateObj) {
				var wasVal = state.dictState;
				state.dictState = stateObj;
				// Send pressed during recording waited for the polished text; send it now.
				var sendImmediately = stateObj === 'idle' && wasVal !== 'idle' && state.dictSend;
				if (stateObj === 'idle') state.dictSend = false;
				if (state.activeId !== teamAtStart) return;
				var field0 = stateObj === 'idle' && wasHeard ? state.el.querySelector('.tm-input') : null;
				if (field0) {
					field0.value = DICTATE.joinText(state.dictBase, wasHeard);
					wasHeard = '';
					state.pending = null;
					autoGrow(field0);
					renderHint();
				}
				var button = state.el.querySelector('.tm-mic');
				if (!button) return;
				button.classList.toggle('is-rec', stateObj !== 'idle');
				button.setAttribute('aria-pressed', stateObj === 'listening' ? 'true' : 'false');
				var labelEl = tr(
					stateObj === 'idle'
						? 'teams.mic'
						: stateObj === 'transcribing'
							? 'teams.mic_busy'
							: 'teams.mic_stop',
				);
				button.setAttribute('aria-label', labelEl);
				button.title = labelEl;
				button.innerHTML = iconSvg(
					stateObj === 'idle' ? 'mic' : stateObj === 'transcribing' ? 'loader' : 'square',
				);
				if (sendImmediately) {
					sendFn();
					return;
				}
				if (stateObj === 'idle') {
					var field = state.el.querySelector('.tm-input');
					if (field) field.focus();
				}
			},
			onError: function (codeVal) {
				// Switched-off iOS Dictation gets a note saying where to enable it.
				var isIOS = DICTATE.isIOS && DICTATE.isIOS();
				showNote(
					tr(
						codeVal === 'denied'
							? isIOS
								? 'dict.denied_ios'
								: 'teams.mic_denied'
							: codeVal === 'service'
								? isIOS
									? 'dict.service_ios'
									: 'dict.service'
								: codeVal === 'unsupported'
									? 'teams.mic_unsupported'
									: codeVal === 'nothing'
										? DICTATE.nothingKey
											? DICTATE.nothingKey()
											: 'dict.nothing'
										: 'teams.mic_failed',
					),
				);
			},
		});
		state.dict.start();
	}

	function endMic() {
		if (state && state.dict && state.dict.active()) state.dict.stop();
	}

	// ---- replying ---- What replying to `msg` carries: author name, preview for the bar, the quote (only
	// `piece` when part was selected) and the assistant to call. Replying to an assistant calls it too unless
	// someone else is mentioned.
	function replyTo(msg, piece) {
		if (!msg || !state.team) return null;
		var isMine = msg.author_kind === 'owner';
		var authorMember = isMine
			? null
			: findMember(state.team.members, msg.author_ref) ||
				(state.team.authors || {})[msg.author_ref] ||
				null;
		var whoVal = isMine
			? tr('teams.owner')
			: authorMember
				? authorMember.name || authorMember.slug || msg.author_ref
				: msg.author_ref || tr('teams.system');
		var quotes = quoteModule();
		var shortPiece = function (cnt) {
			return quotes ? quotes.xemTruoc(piece, cnt) : piece.replace(/\s+/g, ' ').slice(0, cnt);
		};
		var isActive = authorMember && findMember(state.team.members, msg.author_ref);
		return {
			id: Number(msg.id),
			who: whoVal,
			preview: piece ? shortPiece(160) : plainPreview(msg.content, 160),
			quote: whoVal + ': ' + (piece || plainPreview(msg.content, 280)),
			key:
				!isMine && isActive && (!isActive.status || isActive.status === 'active')
					? msg.author_ref
					: '',
		};
	}

	// A NAOTA_CARD button inside an assistant message sends its words as the owner's reply in this team.
	function sendReplyFromCard(button, textVal) {
		var hostEl = button && button.closest && button.closest('.tm-msg');
		var targetEl = hostEl ? replyTo(findMsg(Number(hostEl.getAttribute('data-mid'))), '') : null;
		textVal = String(textVal || '').trim();
		if (!targetEl || !textVal || state.team.status === 'archived') return;
		var quotes = quoteModule();
		var bodyEl = {
			text: quotes ? quotes.ghep(targetEl.quote, textVal) : textVal,
			mentions: targetEl.key ? [targetEl.key] : [],
			as_job: false,
			client_msg_id: newClientId(),
		};
		var teamAtStart = state.activeId;
		var postFn = function () {
			return request('POST', teamPath('/messages'), bodyEl)
				.then(function (resp) {
					if (state.activeId !== teamAtStart) return;
					if (resp.code !== 200) {
						showError(resp);
						return;
					}
					fetchMessages(false);
					fetchQueue();
				})
				.catch(function () {
					showNote(tr('teams.err_network'), postFn);
				}); // a retry reuses the client id, so it never posts twice
		};
		postFn();
	}

	function beginReply(msgId) {
		var msg = findMsg(Number(msgId));
		if (!msg || !state.team) return;
		// Quote only the selected part, read before the redraw clears the selection.
		var acts = msgActions();
		var node = state.el.querySelector('.tm-msg[data-mid="' + Number(msg.id) + '"]');
		state.replyTo = replyTo(msg, acts && acts.selectedIn && node ? acts.selectedIn(node) : '');
		if (!state.replyTo) return;
		state.picker = null;
		state.pending = null;
		renderMessages(false);
		renderComposer();
		// The reply bar makes the composer taller; keep the latest message visible if it was.
		if (!state.scroll || state.scroll.stuck()) scrollToLatest(false);
		var field = state.el.querySelector('.tm-input');
		if (field) {
			try {
				field.focus();
			} catch (ev) {}
		}
	}

	// Tapping the quote on an owner message scrolls to the quoted words and highlights them briefly
	// (quote-jump.js). Only the text after "Name: " is searched. Older pages load until it shows; the message
	// is looked up again after each redraw.
	function gotoQuoted(button) {
		var quoteJump = typeof window !== 'undefined' && window.NaotaQuoteJump;
		var hostEl = button && button.closest && button.closest('.tm-msg');
		if (!quoteJump || !hostEl || !state) return;
		var msgId = hostEl.getAttribute('data-mid'),
			clientId = hostEl.getAttribute('data-cid');
		var msg = msgId ? findMsg(Number(msgId)) : null;
		var part =
			!msg && clientId
				? state.outbox.filter(function (it) {
						return it.cid === clientId;
					})[0]
				: null;
		var quotes = quoteModule();
		var textVal = msg
			? String(msg.content == null ? '' : msg.content)
			: part
				? String(part.text || '')
				: '';
		var quoteObj = quotes ? quotes.tach(skillSplit(textVal).rest).quote : '';
		var selfEl = function () {
			return state.el.querySelector(
				msgId
					? '.tm-msgs [data-mid="' + Number(msgId) + '"]'
					: '.tm-msgs [data-cid="' + String(clientId).replace(/"/g, '') + '"]',
			);
		};
		quoteJump.go({
			quote: splitQuote(quoteObj).words,
			candidates: function () {
				var boxEl = state.el.querySelector('.tm-msgs');
				return boxEl ? quoteJump.before(boxEl.querySelectorAll('.tm-msg[data-mid]'), selfEl()) : [];
			},
			roots: function (node) {
				return Array.prototype.slice.call(node.querySelectorAll('.tm-text'));
			},
			scroller: function () {
				return state.el.querySelector('.tm-msgs');
			},
			beforeScroll: function () {
				if (state.scroll) state.scroll.setStuck(false);
			},
			loadOlder: function () {
				return fetchOlder();
			},
			flashClass: 'tm-msg-flash',
		});
	}

	// Copy text, as in the main chat: an assistant answer as visible markdown without hidden blocks, owner
	// words without the earlier quote.
	function copyTextOf(msg) {
		if (!msg) return '';
		var textVal = String(msg.content == null ? '' : msg.content);
		if (msg.author_kind === 'owner') {
			var quotes = quoteModule();
			var skillParts = skillSplit(textVal);
			return quotes ? quotes.tach(skillParts.rest).rest : skillParts.rest;
		}
		var viewModel = typeof window !== 'undefined' && window.NaotaVisibleMarkdown;
		return viewModel ? viewModel(textVal) : textVal;
	}

	function copyMessage(msgId) {
		var msg = findMsg(Number(msgId));
		if (!msg) return;
		var acts = msgActions();
		var textVal = copyTextOf(msg);
		// chat-acts.js copies via the clipboard API or a textarea fallback on plain HTTP; the note reports the
		// outcome.
		var runFn = acts && acts.copy ? acts.copy(textVal) : Promise.resolve(false);
		runFn.then(function (isOk) {
			if (state) showNote(tr(isOk ? 'teams.copied' : 'common.copy_fail'));
		});
		state.picker = null;
		renderMessages(false);
	}

	// ---- rename / delete ----

	function findTeam(ident) {
		if (state.team && state.team.team_id === ident) return state.team;
		for (var idx = 0; idx < state.teams.length; idx++)
			if (state.teams[idx].team_id === ident) return state.teams[idx];
		return null;
	}

	function storeRename(ident, valueText) {
		var tm = findTeam(ident);
		var nameText = String(valueText || '').trim();
		state.renaming = '';
		state.renamingHead = false;
		if (!tm || !nameText || nameText === tm.name) {
			if (tm && !nameText) showNote(tr('teams.name_empty'));
			renderList();
			renderHeader();
			return;
		}
		request('PATCH', '/teams/' + qv(ident), { name: nameText }).then(
			function (resp) {
				if (resp.code !== 200) {
					showError(resp);
					renderList();
					renderHeader();
					return;
				}
				state.teams.forEach(function (it) {
					if (it.team_id === ident) it.name = nameText;
				});
				state.teamNames[ident] = nameText;
				if (state.team && state.team.team_id === ident && resp.j.team) state.team = resp.j.team;
				renderList();
				renderHeader();
				if (state.side) renderSide(true);
			},
			function () {
				showNote(tr('teams.err_network'));
				renderList();
				renderHeader();
			},
		);
	}

	// The server deletes only archived teams, so an active team is archived then deleted behind a single
	// confirmation.
	function removeTeam(ident) {
		var tm = findTeam(ident);
		if (!tm) return;
		if (typeof confirm === 'function' && !confirm(tr('teams.delete_confirm', { name: tm.name })))
			return;
		var archivedRows =
			tm.status === 'archived'
				? Promise.resolve({ code: 200, j: {} })
				: request('PATCH', '/teams/' + qv(ident), { status: 'archived' });
		archivedRows.then(
			function (resp) {
				if (resp.code !== 200) return showError(resp);
				return request('DELETE', '/teams/' + qv(ident)).then(function (resp2) {
					if (resp2.code !== 200) {
						showError(resp2);
						fetchTeams(false);
						return;
					}
					if (state.activeId === ident) {
						state.activeId = '';
						state.team = null;
						state.queue = null;
						state.msgs = [];
						state.view = 'list';
						state.side = false;
						state.picker = null;
						state.picked = [];
						state.filterTask = '';
						state.turns = [];
						state.replyTo = null;
					}
					state.teams = state.teams.filter(function (it) {
						return it.team_id !== ident;
					});
					renderAll(false);
					showNote(tr('teams.deleted', { name: tm.name }));
					fetchTeams(false);
				});
			},
			function () {
				showNote(tr('teams.err_network'));
			},
		);
	}

	// Opens the assistant's own settings editor (as on the Assistants page) over the chat.
	function showAgentSettings(slugVal) {
		if (!slugVal) return;
		state.picker = null;
		var STUDIO = typeof window !== 'undefined' && window.NaotaStudio;
		if (STUDIO && STUDIO.editAgent) {
			STUDIO.editAgent(
				{ slug: slugVal },
				{
					chatButton: true,
					onSaved: function () {
						fetchTeam();
						fetchMessages(false);
					},
				},
			);
			return;
		}
		if (window.NaotaWorkspace && window.NaotaWorkspace.openCommand)
			window.NaotaWorkspace.openCommand('agent', slugVal);
	}

	// Single-line composer that grows with its text up to about five lines, then scrolls.
	function autoGrow(inputEl) {
		if (!inputEl) return;
		inputEl.style.height = 'auto';
		inputEl.style.height = Math.min(inputEl.scrollHeight || 0, INPUT_MAX_HEIGHT) + 'px';
	}

	function scanNow() {
		var inputEl = state.el.querySelector('.tm-input');
		return state.team
			? mentionScan(inputEl ? inputEl.value : '', state.team.members, state.picked)
			: { keys: [], ambiguous: [] };
	}

	function mentionsNow() {
		return scanNow().keys;
	}

	// ---- typed-out reveal ---- A new assistant message arriving live appears block by block (paragraph, list
	// item, code block); several arriving together play in order, each hidden until the previous finishes.
	// History, owner messages, a hidden tab and reduced motion show everything at once. Progress lives in
	// state.rv so list redraws keep it.
	var REVEAL_INTERVAL_MS = 110,
		REVEAL_STEP_LIMIT = 40;
	function revealDisabled() {
		try {
			if (typeof document !== 'undefined' && document.hidden) return true;
			return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
		} catch (ev) {
			return true;
		}
	}
	function scheduleReveal(msg) {
		if (!msg || msg.author_kind !== 'agent' || revealDisabled()) return;
		state.rv = state.rv || { active: null, shown: 0, queue: [], timer: null };
		if (state.rv.active === null) {
			state.rv.active = Number(msg.id);
			state.rv.shown = 0;
		} else state.rv.queue.push(Number(msg.id));
	}
	function revealChunks(msgNode) {
		var rootEl = msgNode.querySelector('.tm-text .bubble') || msgNode.querySelector('.tm-text');
		if (!rootEl) return [];
		var children = Array.prototype.slice.call(rootEl.children || []);
		return children.length ? children : [rootEl];
	}
	function runReveal(boxEl) {
		var rvVal = state.rv;
		if (!rvVal || rvVal.active === null || !boxEl) return;
		rvVal.queue.forEach(function (ident) {
			var widthVal = boxEl.querySelector('[data-mid="' + ident + '"]');
			if (widthVal) widthVal.classList.add('tm-rv-wait');
		});
		var node = boxEl.querySelector('[data-mid="' + rvVal.active + '"]');
		if (!node) {
			nextRevealStep();
			return;
		}
		var blockList = revealChunks(node);
		node.classList.add('tm-rv-on');
		blockList.forEach(function (other, idx) {
			other.classList.toggle('tm-rv-hide', idx >= rvVal.shown);
		});
		if (!rvVal.timer) {
			rvVal.timer = setTimeout(function () {
				rvVal.timer = null;
				if (!state || state.rv !== rvVal) return;
				// Cap the number of steps so long answers still finish quickly.
				rvVal.shown += Math.max(1, Math.ceil(blockList.length / REVEAL_STEP_LIMIT));
				if (rvVal.shown >= blockList.length) {
					node.classList.remove('tm-rv-on');
					blockList.forEach(function (other) {
						other.classList.remove('tm-rv-hide');
					});
					nextRevealStep();
					return;
				}
				var msgList = state.el && state.el.querySelector('.tm-msgs');
				var isAtEnd = !state.scroll || state.scroll.stuck();
				runReveal(msgList);
				if (isAtEnd) scrollToLatest(false);
			}, REVEAL_INTERVAL_MS);
		}
	}
	function nextRevealStep() {
		var rvVal = state.rv;
		if (!rvVal) return;
		if (rvVal.timer) {
			clearTimeout(rvVal.timer);
			rvVal.timer = null;
		}
		rvVal.active = rvVal.queue.length ? rvVal.queue.shift() : null;
		rvVal.shown = 0;
		var msgList = state.el && state.el.querySelector('.tm-msgs');
		if (!msgList) return;
		// Follow the reveal downward only when the owner is at the latest message; reading higher up keeps the view
		// still.
		var isAtEnd = !state.scroll || state.scroll.stuck();
		var widthVal =
			rvVal.active !== null ? msgList.querySelector('[data-mid="' + rvVal.active + '"]') : null;
		if (widthVal) widthVal.classList.remove('tm-rv-wait');
		if (rvVal.active !== null) runReveal(msgList);
		if (isAtEnd) scrollToLatest(false);
	}
	function haltReveal() {
		if (state && state.rv && state.rv.timer) clearTimeout(state.rv.timer);
		if (state) state.rv = null;
	}

	function jobView() {
		return {
			openFin: state.openFin,
			archOpen: state.archOpen,
			members: state.team ? state.team.members : [],
			accEdit: state.accEdit,
			leaderKey: state.team ? state.team.leader_key : '',
			fold: state.jobFold,
			finPage: state.finPage,
			archPage: state.archPage,
			archQuery: state.archQuery,
			details: state.jobDetails,
			fullReport: state.fullReport,
			reply: JOB_REPLY_DRAFT,
		};
	}

	// The archive lists jobs without results (there can be hundreds); a job's report loads when opened.
	function fetchJobDetail(ident) {
		var listGroups = state.queue || {};
		var jobItem = (listGroups.archived || [])
			.concat(listGroups.finished || [])
			.filter(function (jobRec) {
				return jobRec.id === ident;
			})[0];
		if (!jobItem || jobItem.result !== undefined || !jobItem.task_id) return;
		var knownSet = state.jobDetails[jobItem.task_id];
		if (knownSet && knownSet !== 'error') return;
		state.jobDetails[jobItem.task_id] = 'loading';
		var teamAtStart = state.activeId;
		request('GET', teamPath('/tasks/' + qv(jobItem.task_id))).then(function (resp) {
			if (!state || state.activeId !== teamAtStart) return;
			var taskItem = resp.code === 200 && resp.j ? resp.j.task : null;
			state.jobDetails[jobItem.task_id] = taskItem
				? {
						result: taskItem.result || '',
						steps: resp.j.steps || [],
						created_at: taskItem.created_at,
						updated_at: taskItem.updated_at,
					}
				: 'error';
			if (state.side && state.tab === 'jobs') renderSide(true);
		});
	}

	// Typing in the archive search redraws only rows and pager, so the box keeps focus and caret.
	function renderArchive() {
		var rowList = state.el.querySelector('.tm-side-body .tm-jb-archive');
		if (!rowList) return;
		var viewObj = jobView();
		var listEl = jobsFiltered((state.queue || {}).archived || [], viewObj.archQuery);
		var pageEl = clampPageNo(viewObj.archPage, listEl.length);
		rowList.innerHTML = archiveListMarkup(listEl, pageEl, viewObj);
		var headEl = state.el.querySelector('.tm-side-body .tm-qhead-arch');
		var oldVal = headEl && headEl.querySelector('.tm-jb-pg');
		if (oldVal) oldVal.parentNode.removeChild(oldVal);
		if (headEl) headEl.insertAdjacentHTML('beforeend', pagerMarkup('arch', pageEl, listEl.length));
	}

	function markJobsSeen(idList, stateVal) {
		return request('POST', '/jobs/marks', {
			brain: currentBrain(),
			ids: idList,
			state: stateVal,
		}).then(function (resp) {
			if (resp.code !== 200) return showError(resp);
			if (stateVal === 'archived' && idList.indexOf(state.openFin) >= 0) state.openFin = null;
			return fetchQueue();
		});
	}

	// ---- pinned messages ---- Pins already feed every member turn (team_runner._context); this strip shows
	// the newest pin, the count and that the team follows them. Tap a pin to jump, open the list to see or
	// unpin all.
	function pinsHtml(pinList, open, context) {
		pinList = (pinList || []).slice().reverse(); // newest first
		if (!pinList.length) return '';
		var whoVal = function (part) {
			if (part.author_kind === 'owner') return tr('teams.owner');
			var item =
				findMember(context.members, part.author_ref) || (context.authors || {})[part.author_ref];
			return item
				? item.name || item.slug
				: part.author_kind === 'agent'
					? part.author_ref
					: tr('teams.system');
		};
		var pinRowMarkup = function (part, it) {
			return (
				'<div class="tm-pin-row"><button type="button" class="tm-pin-go" data-jump="' +
				escapeHtml(part.id) +
				'" data-ts="' +
				escapeHtml(part.ts) +
				'" title="' +
				escapeHtml(tr('teams.quote_open')) +
				'"><b>' +
				escapeHtml(whoVal(part)) +
				'</b>' +
				escapeHtml(plainPreview(part.content, 160)) +
				'</button>' +
				(it
					? '<button type="button" class="tm-bar-x" data-decision="' +
						escapeHtml(part.id) +
						'" data-on="0" aria-label="' +
						escapeHtml(tr('teams.decision_unpin')) +
						'" title="' +
						escapeHtml(tr('teams.decision_unpin')) +
						'">' +
						iconSvg('x') +
						'</button>'
					: '') +
				'</div>'
			);
		};
		var pinToTop =
			'<div class="tm-pin-head"><span class="tm-pin-ico" aria-hidden="true">' +
			iconSvg('pin') +
			'</span>' +
			'<span class="tm-pin-title">' +
			escapeHtml(tr('teams.pins_title', { n: pinList.length })) +
			'</span>' +
			'<span class="tm-pin-note">' +
			escapeHtml(tr('teams.pins_note')) +
			'</span>' +
			'<button type="button" class="tm-bar-x tm-pin-toggle" aria-expanded="' +
			(open ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(tr(open ? 'teams.pins_close' : 'teams.pins_open')) +
			'" title="' +
			escapeHtml(tr(open ? 'teams.pins_close' : 'teams.pins_open')) +
			'">' +
			iconSvg(open ? 'chevron-up' : 'chevron-down') +
			'</button></div>';
		return (
			pinToTop +
			(open
				? '<div class="tm-pin-list">' +
					pinList
						.map(function (part) {
							return pinRowMarkup(part, true);
						})
						.join('') +
					'</div>'
				: pinRowMarkup(pinList[0], false))
		);
	}
	function renderPins() {
		var node = state && state.el && state.el.querySelector('.tm-pinbar');
		if (!node) return;
		var markup =
			state.team && !state.filterTask
				? pinsHtml(state.pinned, !!state.pinsOpen, context(null))
				: '';
		node.innerHTML = markup;
		node.hidden = !markup;
	}

	// ---- who is typing ---- Strip above the input listing members whose turn is running, with pictures, fed
	// by team_typing events and GET /teams/{id}. Two or more members fold into one row of overlapping faces
	// with "N members are working" and an arrow to unfold the full list; a single member keeps its named line.
	var TYPING_FACE_LIMIT = 5;
	function typingLines(listEl) {
		var seenMap = {},
			rowList = [];
		(listEl || []).forEach(function (tm) {
			if (!tm || !tm.agent_key || seenMap[tm.agent_key]) return;
			seenMap[tm.agent_key] = 1;
			rowList.push(tm);
		});
		return rowList;
	}
	function typingHtml(listEl, memberList, open) {
		var rowList = typingLines(listEl);
		if (!rowList.length) return '';
		var dotsEl = '<span class="tm-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
		function lineText(tm) {
			var msg = findMember(memberList, tm.agent_key) || { name: tm.agent_key };
			var nameText = msg.name || msg.slug || tm.agent_key;
			var replyObj = /reply|volunteer/.test(String(tm.role || ''));
			return (
				'<span class="tm-typing-who">' +
				agentAvatarMarkup(msg, 18) +
				'<span class="tm-typing-text">' +
				escapeHtml(tr(replyObj ? 'teams.typing_reply' : 'teams.typing_work', { name: nameText })) +
				'</span>' +
				dotsEl +
				'</span>'
			);
		}
		if (rowList.length === 1) return lineText(rowList[0]);
		var faceList =
			rowList
				.slice(0, TYPING_FACE_LIMIT)
				.map(function (tm) {
					return agentAvatarMarkup(
						findMember(memberList, tm.agent_key) || { name: tm.agent_key },
						22,
					);
				})
				.join('') +
			(rowList.length > TYPING_FACE_LIMIT
				? '<span class="tm-typing-plus">+' + (rowList.length - TYPING_FACE_LIMIT) + '</span>'
				: '');
		var labelText = tr(open ? 'teams.typing_fold' : 'teams.typing_unfold');
		return (
			(open ? '<div class="tm-typing-list">' + rowList.map(lineText).join('') + '</div>' : '') +
			'<button type="button" class="tm-typing-sum" data-typing-toggle="1" aria-expanded="' +
			(open ? 'true' : 'false') +
			'" aria-label="' +
			escapeHtml(labelText) +
			'" title="' +
			escapeHtml(labelText) +
			'"><span class="tm-typing-faces" aria-hidden="true">' +
			faceList +
			'</span><span class="tm-typing-text">' +
			escapeHtml(tr('teams.typing_many', { n: rowList.length })) +
			'</span>' +
			dotsEl +
			'<span class="tm-typing-chev" aria-hidden="true">' +
			iconSvg(open ? 'chevron-down' : 'chevron-up') +
			'</span></button>'
		);
	}
	function renderTyping() {
		var node = state && state.el && state.el.querySelector('.tm-typing');
		if (!node) return;
		// Down to one or zero workers: the next crowd starts folded.
		if (typingLines(state.typing).length < 2) state.typingOpen = false;
		var markup = state.team ? typingHtml(state.typing, state.team.members, !!state.typingOpen) : '';
		node.innerHTML = markup;
		node.hidden = !markup;
		node.classList.toggle('is-open', !!state.typingOpen);
	}

	function renderHint() {
		var hintNode = state.el.querySelector('.tm-hint');
		if (!hintNode || !state.team) return;
		var scanRes = scanNow();
		var markup = composerHint({
			mentions: scanRes.keys,
			all: scanRes.all,
			ambiguous: scanRes.ambiguous,
			asJob: state.asJob,
			cap: (state.team.caps || {}).mentions,
			members: state.team.members,
			leaderKey: state.team.leader_key,
		});
		hintNode.textContent = markup.text;
		hintNode.hidden = !markup.text;
		var callList = state.el.querySelector('.tm-calls');
		if (callList) {
			var character = callsHtml(scanRes.keys, state.team.members, scanRes.all);
			callList.innerHTML = character;
			callList.hidden = !character;
		}
		hintNode.classList.toggle('tm-hint-bad', !markup.ok);
		var sendFn = state.el.querySelector('.tm-send');
		if (sendFn) sendFn.disabled = !markup.ok || state.team.status === 'archived';
	}

	// Typing in a side panel text field (team name, limits, grant box) blocks panel redraws from team events so
	// input is not lost. Radios and checkboxes do not count.
	function typingTimer(rootEl) {
		var item = document.activeElement;
		if (!item || !rootEl.contains(item)) return false;
		if (item.tagName === 'TEXTAREA' || item.tagName === 'SELECT') return true;
		return item.tagName === 'INPUT' && !/^(radio|checkbox|button|submit)$/i.test(item.type || '');
	}

	function renderSide(forced) {
		var sidePanel = state.el.querySelector('.tm-side');
		if (!sidePanel) return;
		if (!forced && state.side && !sidePanel.hidden && typingTimer(sidePanel)) return;
		sidePanel.hidden = !state.side || !state.team;
		var pageEl = state.el.querySelector('.tm-page');
		if (pageEl) pageEl.setAttribute('data-side', sidePanel.hidden ? '0' : '1');
		var scrimEl = state.el.querySelector('.tm-scrim');
		if (scrimEl) scrimEl.hidden = sidePanel.hidden;
		if (sidePanel.hidden) {
			sidePanel.innerHTML = '';
			return;
		}
		var kept = sidePanel.querySelector('.tm-side-body');
		var topVal = kept ? kept.scrollTop : 0;
		// Forced redraw while typing in the archive search restores the caret.
		var typingList =
			typeof document !== 'undefined' &&
			document.activeElement &&
			sidePanel.contains(document.activeElement) &&
			document.activeElement.classList.contains('tm-as-q')
				? document.activeElement.selectionStart
				: -1;
		var tabList = sideTabsHtml(state.tab, state.queue);
		var bodyEl =
			state.tab === 'info'
				? state.assets
					? assetsHtml(state.assets, (state.info && state.info.counts) || {})
					: infoTabMarkup(state.team)
				: state.tab === 'jobs'
					? queueHtml(state.queue, jobView())
					: teamTabHtml(state.team, state.agents, {
							openMember: state.openMember,
							advOpen: state.advOpen,
							turns: state.turns,
							mandateEdit: state.mandateEdit,
						});
		sidePanel.innerHTML =
			'<div class="tm-bar tm-side-bar"><div class="tm-tabs" role="tablist">' +
			tabList +
			'</div>' +
			'<button type="button" class="ws-btn tm-icon tm-close" aria-label="' +
			escapeHtml(tr('teams.close')) +
			'" title="' +
			escapeHtml(tr('teams.close')) +
			'">' +
			iconSvg('x') +
			'</button></div><div class="tm-side-body" role="tabpanel" aria-label="' +
			escapeHtml(tr(TAB_LABEL_KEYS[state.tab])) +
			'">' +
			bodyEl +
			'</div>';
		var nbVal = sidePanel.querySelector('.tm-side-body');
		if (nbVal && kept) nbVal.scrollTop = topVal;
		var qualityBox = typingList >= 0 ? sidePanel.querySelector('.tm-as-q') : null;
		if (qualityBox) {
			try {
				qualityBox.focus({ preventScroll: true });
				qualityBox.setSelectionRange(typingList, typingList);
			} catch (ev) {
				// older browsers
			}
		}
		wireSideResize(sidePanel);
		if (window.NaotaPulse) {
			Array.prototype.forEach.call(
				sidePanel.querySelectorAll('.tm-pulse[data-pulse-slug]'),
				function (node) {
					var nameList = {};
					nameList[state.team.team_id] = state.team.name || '';
					window.NaotaPulse.mount(node, {
						slug: node.getAttribute('data-pulse-slug'),
						brain: currentBrain(),
						only: node.getAttribute('data-pulse-ctx'),
						teamNames: nameList,
					});
				},
			);
		}
		if (window.NaotaAgentJudge && window.NaotaAgentJudge.hydrate)
			window.NaotaAgentJudge.hydrate(sidePanel);
		restoreJobReplyDraft(false);
	}

	function renderAll(stickToBottom) {
		renderPageBody();
		renderList();
		renderHeader();
		renderJobs();
		renderMessages(stickToBottom);
		renderComposer();
		renderSide();
	}

	// Remember which control opened the panel so closing returns focus to it.
	function showSidePanel(tabName, openerEl) {
		if (openerEl && openerEl.matches)
			state.sideOpener = openerEl.matches('.tm-jobs-chip')
				? '.tm-jobs-chip'
				: openerEl.matches('.tm-gear')
					? '.tm-gear'
					: openerEl.matches('.tm-ava-btn')
						? '.tm-ava-btn'
						: null;
		state.side = true;
		state.tab = tabName;
		state.tabAuto = false;
		storeSideState(true);
		renderSide(true);
		renderHeader();
		if (tabName === 'team')
			fetchAgents().then(function () {
				if (state.side && state.tab === 'team') renderSide();
			});
		if (tabName === 'info') {
			fetchInfo();
			fetchFolder();
		}
		var firstEl = state.el.querySelector('.tm-side .tm-tab[aria-selected="true"]');
		if (firstEl) firstEl.focus();
	}

	// Fix-it button on a failed reply row.
	function replyAction(kindName, slugVal, button) {
		if (kindName === 'models') {
			if (typeof window !== 'undefined' && window.NaotaNav && window.NaotaNav.go)
				window.NaotaNav.go('models');
			return;
		}
		if (kindName === 'agent') {
			if (
				typeof window !== 'undefined' &&
				window.NaotaWorkspace &&
				window.NaotaWorkspace.openCommand
			) {
				window.NaotaWorkspace.openCommand('agent', slugVal);
			}
			return;
		}
		if (kindName === 'resume')
			return request('PATCH', teamPath(), { status: 'active' }).then(function (resp) {
				applyResult(resp, renderAll);
			});
		showSidePanel('team', button);
	}

	function hideSidePanel() {
		state.side = false;
		state.assets = null;
		storeSideState(false);
		renderSide(true);
		renderHeader();
		var goBack =
			state.el.querySelector(state.sideOpener || '.tm-gear') || state.el.querySelector('.tm-gear');
		if (goBack) goBack.focus();
	}

	function lessonTitles(quoteItem) {
		if (!quoteItem) return;
		['running', 'waiting', 'blocked'].forEach(function (key) {
			(quoteItem[key] || []).forEach(function (tm) {
				state.taskTitles[tm.id] = tm.title;
			});
		});
	}

	function fetchTeams(appendRows) {
		var urlText = '/teams' + (appendRows && state.next ? '?before=' + qv(state.next) : '');
		var stateAtCall = state,
			brainKey = currentBrain();
		return request('GET', urlText).then(function (resp) {
			// Drop a list requested by an earlier render or for another brain; a late answer once showed another
			// brain's teams and opening one said "not found".
			if (state !== stateAtCall || currentBrain() !== brainKey) return;
			if (resp.code !== 200) return showError(resp);
			state.teams = appendRows ? state.teams.concat(resp.j.teams || []) : resp.j.teams || [];
			state.next = resp.j.next || null;
			state.loaded = true;
			state.teams.forEach(function (tm) {
				state.teamNames[tm.team_id] = tm.name;
			});
			renderList();
			if (!state.team) renderMessages(false);
			// A team requested from outside the page (inbox click) opens once the list arrives.
			if (pendingIsOpen) {
				var wanted = pendingIsOpen,
					wantedTask = pendingJob;
				pendingIsOpen = null;
				pendingJob = '';
				state.autoOpened = true;
				selectTeam(wanted, wantedTask);
			} else if (!appendRows && !state.autoOpened && !state.activeId) {
				// Land in the most recently used team, once per visit; going back to the list stays there.
				state.autoOpened = true;
				var lastTime = lastWorkedTeam(state.teams);
				if (lastTime) selectTeam(lastTime.team_id);
			}
		});
	}

	var pendingIsOpen = null,
		pendingJob = '';
	// Open a team from outside the page (inbox, push notification). If the Teams page is showing with its list
	// loaded, open right away; otherwise remember the id, navigate, and fetchTeams opens it. `taskIdent` also
	// filters the chat to that job.
	function open(teamIdent, taskIdent) {
		teamIdent = String(teamIdent || '');
		if (!teamIdent) return;
		pendingIsOpen = teamIdent;
		pendingJob = String(taskIdent || '');
		if (state && state.el && state.el.isConnected && state.loaded) {
			pendingIsOpen = null;
			pendingJob = '';
			selectTeam(teamIdent, taskIdent);
			return;
		}
		if (typeof window !== 'undefined' && window.NaotaNav && window.NaotaNav.go)
			window.NaotaNav.go('teams');
	}

	function fetchAgents() {
		return request('GET', '/resonance/agents').then(function (resp) {
			if (resp.code === 200) state.agents = resp.j.agents || [];
		});
	}

	function fetchQueue() {
		if (!state.activeId) return Promise.resolve();
		var teamAtStart = state.activeId;
		return request('GET', teamPath('/queue')).then(function (resp) {
			if (resp.code !== 200 || state.activeId !== teamAtStart) return;
			state.queue = resp.j;
			lessonTitles(state.queue);
			renderHeader();
			renderJobs();
			if (state.tab === 'jobs') renderSide();
		});
	}

	// The open team was deleted (by a tool or another tab): return to the empty state instead of keeping a
	// composer that can only fail.
	function dropClosed(ident) {
		if (!state || state.activeId !== ident) return;
		state.activeId = '';
		state.team = null;
		state.queue = null;
		state.msgs = [];
		state.view = 'list';
		state.side = false;
		state.picker = null;
		state.draft = null;
		state.picked = [];
		state.filterTask = '';
		state.turns = [];
		renderAll(false);
		showNote(tr('teams.gone'));
	}

	function fetchTeam() {
		if (!state.activeId) return Promise.resolve();
		var teamAtStart = state.activeId;
		return request('GET', teamPath()).then(function (resp) {
			if (state.activeId !== teamAtStart) return;
			if (resp.code === 404) return dropClosed(teamAtStart);
			if (resp.code !== 200) return showError(resp);
			state.team = resp.j.team;
			if (resp.j.typing) state.typing = resp.j.typing;
			state.pinned = resp.j.pinned || [];
			renderHeader();
			renderHint();
			renderSide();
			renderTyping();
			renderPins();
		});
	}

	function fetchMessages(olderList) {
		if (!state.activeId) return Promise.resolve();
		// Loading the newest page leaves the older-history mode so new messages append again.
		if (!olderList) state.jumped = null;
		var urlText = state.filterTask
			? teamPath('/tasks/' + qv(state.filterTask))
			: teamPath('/messages');
		if (olderList && state.msgs.length && !state.filterTask)
			urlText += '?before_ts=' + qv(state.msgs[0].ts) + '&before_id=' + qv(state.msgs[0].id);
		var teamAtStart = state.activeId;
		var taskTarget = state.filterTask;
		// Only the newest request for the latest page may replace the list; a late older answer would otherwise
		// wipe a just-stored message.
		var sequence = olderList ? state.msgsSeq : (state.msgsSeq = (state.msgsSeq || 0) + 1);
		return request('GET', urlText).then(function (resp) {
			if (
				state.activeId !== teamAtStart ||
				state.filterTask !== taskTarget ||
				sequence !== state.msgsSeq
			)
				return;
			if (resp.code !== 200) return showError(resp);
			var received = resp.j.messages || [];
			if (!olderList && !taskTarget && received.length) {
				// Socket messages that arrived during this load are newer than the page; keep them.
				var lastItem = Number(received[received.length - 1].id);
				received = received.concat(
					state.msgs.filter(function (msg) {
						return Number(msg.id) > lastItem;
					}),
				);
			}
			// Filtering on a finished job that left the queue: take its name from the job record so the bar shows a
			// name, not an id.
			if (state.filterTask && resp.j.task && resp.j.task.id) {
				state.taskDetail = resp.j;
				state.taskTitles[resp.j.task.id] =
					resp.j.task.title || state.taskTitles[resp.j.task.id] || '';
				received.forEach(function (msg) {
					if (msg.task_id === resp.j.task.id && !msg.task_title)
						msg.task_title = resp.j.task.title || '';
				});
				renderFilterbar();
			}
			state.msgs = olderList ? received.concat(state.msgs) : received;
			state.msgsFor = teamAtStart;
			state.hasMore = !state.filterTask && !!resp.j.has_more;
			// Prepending older messages keeps the reader on the same message.
			if (olderList && state.scroll)
				state.scroll.keep(function () {
					renderMessages(false);
				});
			else renderMessages(!olderList);
		});
	}

	// A team opens on its newest page and older pages load as the owner nears the top. One load at a time,
	// since two loads from the same cursor used to duplicate messages. Resolves true when something was added.
	var OLDER_TRIGGER_PX = 240;
	function fetchOlder() {
		if (!state || !state.activeId || !state.hasMore || state.filterTask || !state.msgs.length)
			return Promise.resolve(false);
		if (state.olderBusy)
			return state.olderBusy.team === state.activeId ? state.olderBusy.p : Promise.resolve(false);
		var isMine = { team: state.activeId },
			cnt = state.msgs.length;
		var boxEl = state.el.querySelector('.tm-msgs');
		var isDone = function () {
			if (state.olderBusy !== isMine) return;
			state.olderBusy = null;
			if (boxEl) boxEl.classList.remove('tm-older-busy');
		};
		state.olderBusy = isMine;
		if (boxEl) boxEl.classList.add('tm-older-busy');
		isMine.p = fetchMessages(true).then(
			function () {
				isDone();
				var hasMore = state.activeId === isMine.team && state.msgs.length > cnt;
				if (hasMore) topUpOlder();
				return hasMore;
			},
			function () {
				isDone();
				return false;
			},
		);
		return isMine.p;
	}

	// A short newest page may not overflow, so the top is never reached by scrolling; load older pages until
	// the chat scrolls. A hidden chat or one still loading fetches nothing.
	function topUpOlder() {
		var boxEl = state && state.el && state.el.querySelector('.tm-msgs');
		if (
			!boxEl ||
			!state.team ||
			!state.hasMore ||
			state.olderBusy ||
			!boxEl.clientHeight ||
			boxEl.scrollHeight > boxEl.clientHeight + 40
		)
			return;
		fetchOlder();
	}

	function handleMsgsScroll(ev) {
		var boxEl = ev && ev.currentTarget;
		if (!state || !boxEl || !state.activeId || !state.team || !state.hasMore || state.olderBusy)
			return;
		if (boxEl.scrollTop < OLDER_TRIGGER_PX) fetchOlder();
	}

	function fetchTurns() {
		if (!state.activeId) return Promise.resolve();
		var teamAtStart = state.activeId;
		return request('GET', teamPath('/turns?since=' + (Date.now() / 1000 - 7 * 86400))).then(
			function (resp) {
				if (state.activeId !== teamAtStart) return;
				if (resp.code === 200) {
					state.turns = resp.j.turns || [];
					if (state.side && state.tab === 'team') renderSide();
				}
			},
		);
	}

	// Last known state of recently opened teams (record, queue, newest messages). Reopening one paints from
	// here at once while the same requests refresh it. Kept outside `state`, which is rebuilt each visit.
	var TEAM_DATA_CACHE = {},
		TEAM_DATA_CACHE_MAX = 12,
		TEAM_DATA_CACHE_MS = 5 * 60 * 1000;
	function rememberTeam() {
		if (
			!state ||
			!state.activeId ||
			!state.team ||
			state.filterTask ||
			(state.jumped !== null && state.jumped !== undefined)
		)
			return;
		TEAM_DATA_CACHE[state.activeId] = {
			at: Date.now(),
			team: state.team,
			queue: state.queue,
			msgs: state.msgs.slice(-60),
			hasMore: state.hasMore || state.msgs.length > 60,
			pinned: state.pinned || [],
			taskTitles: Object.assign({}, state.taskTitles),
		};
		var idList = Object.keys(TEAM_DATA_CACHE);
		if (idList.length > TEAM_DATA_CACHE_MAX) {
			idList.sort(function (item, other) {
				return TEAM_DATA_CACHE[item].at - TEAM_DATA_CACHE[other].at;
			});
			idList.slice(0, idList.length - TEAM_DATA_CACHE_MAX).forEach(function (key) {
				delete TEAM_DATA_CACHE[key];
			});
		}
	}
	function applyTeam(ident) {
		var ctr = TEAM_DATA_CACHE[ident];
		if (!ctr || state.filterTask) return false;
		if (Date.now() - ctr.at > TEAM_DATA_CACHE_MS) {
			delete TEAM_DATA_CACHE[ident];
			return false;
		}
		state.team = ctr.team;
		state.queue = ctr.queue;
		state.msgs = ctr.msgs.slice();
		state.hasMore = ctr.hasMore;
		state.pinned = ctr.pinned;
		state.msgsFor = ident;
		state.taskTitles = Object.assign({}, ctr.taskTitles);
		return true;
	}

	function selectTeam(ident, taskIdent) {
		rememberTeam();
		clearNextSuggestion();
		closeFileDock();
		state.jumped = null;
		state.searchResults = null;
		state.searchQuery = '';
		state.searchOpen = false;
		state.activeId = ident;
		state.view = 'chat';
		state.asJob = false;
		state.pending = null;
		state.filterTask = String(taskIdent || '');
		state.team = null;
		state.queue = null;
		state.msgs = [];
		state.msgsFor = '';
		state.taskTitles = {};
		state.openMember = null;
		state.turns = [];
		// "More above" and any older load in flight belonged to the previous team.
		state.hasMore = false;
		state.olderBusy = null;
		var msgsEl = state.el.querySelector('.tm-msgs');
		if (msgsEl) msgsEl.classList.remove('tm-older-busy');
		state.jobFold = {};
		state.finPage = 0;
		state.archPage = 0;
		state.archQuery = '';
		state.jobDetails = {};
		state.fullReport = {};
		state.openFin = null;
		state.seenAt = 0;
		state.fbQuality = false;
		state.stripOpen = false;
		// On a wide screen a team opens with the side panel showing unless the owner closed it last time (per
		// device); phones keep it as a drawer.
		state.side = sideOpenByDefault();
		// Re-picked once the jobs are known unless the owner chose a tab first (tabAuto).
		var listedSet = (state.teams || []).filter(function (it) {
			return it.team_id === ident;
		})[0];
		state.tabAuto = state.side;
		if (state.side) state.tab = defaultTab(null, listedSet && listedSet.counts);
		state.picker = null;
		state.draft = null;
		state.picked = [];
		state.retrying = {};
		state.replyTo = null;
		state.plusOpen = false;
		state.renamingHead = false;
		clearAttachments(state.atts);
		state.atts = [];
		state.folder = null;
		state.repos = [];
		state.ghIcon = null;
		state.info = null;
		state.infoFind = null;
		state.assets = null;
		state.typing = [];
		state.typingOpen = false;
		state.pinned = [];
		state.pinsOpen = false;
		state.unclamped = {};
		state.listCache = null;
		state.outbox = [];
		haltReveal();
		hideFolderPanel();
		hideGithubPanel();
		endMic();
		var inputEl = state.el.querySelector('.tm-input');
		if (inputEl) inputEl.value = '';
		showNote('');
		applyTeam(ident);
		// Start the requests before drawing: rendering the page takes noticeable time on slow devices, and the
		// round trip now overlaps it.
		var loadCount = Promise.all([fetchTeam(), fetchQueue(), fetchMessages(false)]);
		renderAll(true);
		loadCount.then(function () {
			if (state.activeId !== ident) return;
			if (state.tabAuto && state.side) state.tab = defaultTab(state.queue);
			state.tabAuto = false;
			// The cached view is already on screen; this redraw reuses unchanged message nodes.
			renderAll(true);
			rememberTeam();
			fetchFolder();
			fetchSkills();
			if (state.side && state.tab === 'info') fetchInfo();
			topUpOlder();
		});
		markAsOpened(ident);
	}

	// Whether the side panel is closed on a wide screen, per device; absent means open.
	var SIDE_CLOSED_STORE = 'naota.teams.sideClosed';
	function sideOpenByDefault() {
		var isWide =
			typeof window !== 'undefined' &&
			window.matchMedia &&
			window.matchMedia('(min-width: 1061px)').matches;
		if (!isWide) return false;
		try {
			return localStorage.getItem(SIDE_CLOSED_STORE) !== '1';
		} catch (ev) {
			return true;
		}
	}
	function storeSideState(open) {
		try {
			localStorage.setItem(SIDE_CLOSED_STORE, open ? '0' : '1');
		} catch (ev) {
			// blocked storage just forgets it
		}
	}

	// Tell the server the owner is working in this team so any device opens it next (best effort). The open
	// team is marked read while the page is visible, once per burst of messages.
	var readDelay = null;
	function readLater() {
		clearTimeout(readDelay);
		readDelay = setTimeout(function () {
			if (
				state &&
				state.activeId &&
				state.el &&
				state.el.isConnected &&
				document.visibilityState !== 'hidden'
			)
				markAsOpened(state.activeId);
		}, 800);
	}
	// After being away this long the open team is reloaded, because an iPhone socket can return "open" yet dead
	// and the chat would look frozen. Short app switches reload nothing.
	var AWAY_THRESHOLD_MS = 20000,
		hiddenSince = 0;
	function handleVisible() {
		if (document.visibilityState === 'hidden') {
			hiddenSince = Date.now();
			return;
		}
		var wentAway = hiddenSince && Date.now() - hiddenSince >= AWAY_THRESHOLD_MS;
		hiddenSince = 0;
		if (
			document.visibilityState === 'visible' &&
			state &&
			state.activeId &&
			state.el &&
			state.el.isConnected
		) {
			markAsOpened(state.activeId);
			renderList();
			if (wentAway) {
				if (state.jumped === null || state.jumped === undefined) fetchMessages(false);
				fetchQueue();
				fetchTeam();
			}
		}
	}

	function markAsOpened(ident) {
		var tm = state.teams.filter(function (it) {
			return it.team_id === ident;
		})[0];
		if (tm) {
			tm.owner_at = Date.now() / 1000;
			tm.unread = { n: 0, at: 0 };
		}
		request('POST', '/teams/' + qv(ident) + '/opened', {}).then(
			function () {},
			function () {},
		);
	}

	// Tag filter choice is a per-device convenience in localStorage.
	var TAG_FILTER_STORE = 'naota.teams.tagFilter';
	function loadTagFilter() {
		try {
			return (typeof localStorage !== 'undefined' && localStorage.getItem(TAG_FILTER_STORE)) || '';
		} catch (ev) {
			return '';
		}
	}
	function applyTagFilter(tagVal) {
		state.tagFilter = String(tagVal || '');
		try {
			if (typeof localStorage !== 'undefined')
				localStorage.setItem(TAG_FILTER_STORE, state.tagFilter);
		} catch (ev) {}
	}

	// Row menu Tag picker: tapping toggles a tag, the input adds one, and the menu stays open for several
	// changes.
	function wireTagPicker(boxEl) {
		var tagUi = tagPickerModule();
		var msg = boxEl && state.tagMenu ? boxEl.querySelector('.tm-tag-menu') : null;
		if (!tagUi || !msg) return;
		var ident = state.tagMenu;
		tagUi.bind(
			msg,
			{
				back: function () {
					state.tagMenu = null;
					state.focusRowMenu = true;
					renderList();
				},
				add: function (nameKey) {
					editTags(ident, [nameKey], [], tagUi.FOCUS_INPUT);
				},
				toggle: function (nameKey, isOn, keyName) {
					editTags(ident, isOn ? [] : [nameKey], isOn ? [keyName] : [], keyName);
				},
			},
			state.tagFocus,
		);
		state.tagFocus = null;
	}

	function editTags(ident, addition, dropKeys, focusTarget) {
		var tm = state.teams.filter(function (it) {
			return it.team_id === ident;
		})[0];
		if (!tm || state.tagBusy) return;
		var nextVal = (tm.tags || [])
			.filter(function (grp) {
				return dropKeys.indexOf(tagStoreKey(grp)) < 0;
			})
			.concat(addition);
		state.tagBusy = true;
		request('PATCH', '/teams/' + qv(ident), { tags: nextVal }).then(
			function (resp) {
				state.tagBusy = false;
				if (resp.code !== 200 || !resp.j || !resp.j.team) return applyResult(resp);
				tm.tags = resp.j.team.tags || [];
				if (state.team && state.team.team_id === ident) state.team.tags = tm.tags;
				state.tagFocus = focusTarget;
				renderList();
			},
			function () {
				state.tagBusy = false;
			},
		);
	}

	// ---- files, working folder, info panel ---- A team is a conversation underneath: its documents are that
	// session's assets (/sessions/{id}/assets) and its working folder is the session's pinned folder
	// (/coding/session/...). Uploads one file to /upload with progress and chat-upload.js stall detection (30 s
	// without bytes cuts and retries; a silent server is reported), so chips never spin forever. Resolves
	// {code, j} like request(); rejects with an Error carrying `kind` when retries run out.
	function uploadFn(fileItem, item) {
		var UPLOAD = typeof window !== 'undefined' && window.NaotaUpload;
		if (!UPLOAD) {
			var formData0 = new FormData();
			formData0.append('file', fileItem);
			formData0.append('brain', currentBrain());
			return fetch('/upload', { method: 'POST', body: formData0, credentials: 'same-origin' }).then(
				function (resp) {
					return resp
						.json()
						.catch(function () {
							return {};
						})
						.then(function (jobRec) {
							return { code: resp.status, j: jobRec || {} };
						});
				},
			);
		}
		var attempts = 0;
		var onceFlag = function () {
			var formData = new FormData();
			formData.append('file', fileItem, (item && item.name) || fileItem.name);
			formData.append('brain', currentBrain());
			return UPLOAD.send(formData, function (wasLoaded, totalVal) {
				if (!item) return;
				item.status =
					wasLoaded < 0
						? tr('app.att_saving')
						: tr('app.att_progress', {
								pct: totalVal ? Math.min(99, Math.floor((wasLoaded * 100) / totalVal)) : 0,
							});
				renderAttachStatus(item);
			}).then(
				function (resp) {
					var jobRec = {};
					try {
						jobRec = JSON.parse(resp.text) || {};
					} catch (ev) {
						jobRec = {};
					}
					return { code: resp.status, j: jobRec };
				},
				function (ev) {
					var kindName = (ev && ev.kind) || 'net';
					if ((kindName === 'stall' || kindName === 'net') && attempts < UPLOAD.RETRIES) {
						attempts++;
						if (item) {
							item.status = tr('app.att_retrying', { n: attempts + 1 });
							renderAttachStatus(item);
						}
						return new Promise(function (result0) {
							setTimeout(result0, 1500 * attempts);
						}).then(onceFlag);
					}
					throw ev;
				},
			);
		};
		return onceFlag();
	}

	// Chip text for a failed upload, worded as in the main chat.
	function uploadError(ev) {
		var kindName = (ev && ev.kind) || 'net';
		if (kindName === 'server') return tr('app.att_server_slow');
		if (kindName === 'stall') return tr('app.att_stalled');
		if (kindName === 'client')
			return tr('app.att_client_err', {
				msg: String((ev && (ev.detail || ev.message)) || ev).slice(0, 80),
			});
		return tr('teams.err_network');
	}

	// Progress fires often: update only that chip's status text, since redrawing the composer would steal
	// focus.
	function renderAttachStatus(item) {
		var idx = state.atts.indexOf(item);
		var stateObj =
			idx >= 0 && state.el.querySelector('.tm-chip[data-att="' + idx + '"] .tm-chip-st');
		if (stateObj) stateObj.textContent = item.status || tr('teams.uploading');
	}

	function beginUpload(item) {
		item.busy = true;
		item.err = '';
		item.status = '';
		uploadFn(item.file, item)
			.then(function (resp) {
				item.busy = false;
				if (resp.code !== 200 || !resp.j.staged)
					item.err = (resp.j && (resp.j.error || resp.j.detail)) || tr('teams.attach_err');
				else {
					item.path = resp.j.staged;
					item.file = null;
				}
				renderComposer();
			})
			.catch(function (ev) {
				item.busy = false;
				item.err = uploadError(ev);
				renderComposer();
			});
	}

	// The file input stays attached to the page until a pick completes. A detached input could be garbage
	// collected while iOS Safari prepared several photos, so the change event never fired. One picker at a
	// time; a new pick replaces it.
	var pickerNode = null;
	function discardPicker() {
		if (pickerNode && pickerNode.parentNode) pickerNode.parentNode.removeChild(pickerNode);
		pickerNode = null;
	}
	function pickFiles(handleDone, acceptBox) {
		discardPicker();
		var field = document.createElement('input');
		field.type = 'file';
		if (acceptBox) field.accept = acceptBox;
		else field.multiple = true;
		field.className = 'tm-picker';
		field.style.display = 'none';
		field.addEventListener('change', function () {
			var fileList = Array.prototype.slice.call(field.files || []);
			if (fileList.length) handleDone(fileList);
		});
		// Dialog closed without a pick: drop it (browsers without this event drop it at the next pick).
		field.addEventListener('cancel', function () {
			if (pickerNode === field) discardPicker();
		});
		document.body.appendChild(field);
		pickerNode = field;
		field.click();
		return field;
	}

	function addAttachments(fileList) {
		fileList.slice(0, 10).forEach(function (fileObj) {
			// The File stays on the chip until uploaded so a failed chip can be retried without picking again.
			var item = {
				name: fileObj.name,
				size: fileObj.size,
				kind: /^image\//.test(fileObj.type || '') ? 'image' : 'file',
				path: '',
				busy: true,
				err: '',
				file: fileObj,
			};
			// pictures preview on their chip
			if (item.kind === 'image') {
				try {
					item.url = URL.createObjectURL(fileObj);
				} catch (ev) {
					item.url = '';
				}
			}
			state.atts.push(item);
			beginUpload(item);
		});
		renderComposer();
	}

	// ---- paste and drop ---- The main chat listens on the whole document, so this page handles paste and drop
	// first, stops propagation, and marks itself data-localdrop. Long-paste limits and the preview dialog come
	// from chat-paste.js. File bytes must be read during the event; phones only allow it then.
	function takeFile(fileObj) {
		var readStore;
		try {
			readStore = fileObj.arrayBuffer();
		} catch (ev) {
			return Promise.resolve(fileObj);
		}
		return Promise.resolve(readStore)
			.then(function (chunk) {
				return chunk && chunk.byteLength
					? new File([chunk], fileObj.name || 'anh-dan.png', {
							type: fileObj.type || 'application/octet-stream',
							lastModified: fileObj.lastModified || Date.now(),
						})
					: fileObj;
			})
			.catch(function () {
				return fileObj;
			});
	}
	function attachAllowed() {
		return !!(
			state &&
			state.team &&
			state.team.status !== 'archived' &&
			state.el.querySelector('.tm-input')
		);
	}
	function attachDropped(listEl) {
		Promise.all(listEl.map(takeFile)).then(function (fileList) {
			if (attachAllowed()) addAttachments(fileList);
		});
	}
	function handlePaste(ev) {
		if (!attachAllowed()) return;
		var countdown = ev.clipboardData;
		var fileList = [];
		Array.prototype.forEach.call((countdown && countdown.items) || [], function (entryItem) {
			if (entryItem.kind === 'file') {
				var fileObj = entryItem.getAsFile();
				if (fileObj) fileList.push(fileObj);
			}
		});
		if (fileList.length) {
			ev.preventDefault();
			ev.stopPropagation();
			attachDropped(fileList);
			return;
		}
		// Text within the shared limit pastes normally; beyond it the owner picks inline, attach as .txt or cancel
		// (chat-paste.js).
		var inputEl = ev.target;
		if (!(inputEl && inputEl.classList && inputEl.classList.contains('tm-input'))) return;
		var pasteText = typeof window !== 'undefined' ? window.NaotaPaste : null;
		var txtVal = (countdown && countdown.getData('text/plain')) || '';
		if (!pasteText || !pasteText.isLong(txtVal)) return;
		ev.preventDefault();
		ev.stopPropagation();
		var rangeObj = { start: inputEl.selectionStart, end: inputEl.selectionEnd };
		pasteText.offer(
			txtVal,
			function (valueText) {
				if (attachAllowed()) pasteText.insertAt(inputEl, rangeObj, valueText);
			},
			function (valueText) {
				if (attachAllowed()) addAttachments([pasteText.textFile(valueText)]);
			},
		);
	}
	var dragDepth = 0;
	function hasAnyFiles(ev) {
		return !!(
			ev.dataTransfer && Array.prototype.indexOf.call(ev.dataTransfer.types || [], 'Files') >= 0
		);
	}
	function setDropState(isOn) {
		var boxEl = state && state.el && state.el.querySelector('.tm-composer');
		if (boxEl) boxEl.classList.toggle('is-drop', !!isOn);
	}
	function handleDragEnter(ev) {
		if (hasAnyFiles(ev) && attachAllowed()) {
			dragDepth++;
			setDropState(true);
		}
	}
	function handleDragOver(ev) {
		if (hasAnyFiles(ev) && attachAllowed()) {
			ev.preventDefault();
			ev.dataTransfer.dropEffect = 'copy';
		}
	}
	function handleDragLeave() {
		if (--dragDepth <= 0) {
			dragDepth = 0;
			setDropState(false);
		}
	}
	function handleDrop(ev) {
		dragDepth = 0;
		setDropState(false);
		if (!hasAnyFiles(ev)) return;
		ev.preventDefault();
		ev.stopPropagation();
		if (!attachAllowed()) return;
		attachDropped(Array.prototype.slice.call(ev.dataTransfer.files || []));
	}
	function clearAttachments(listEl) {
		(listEl || []).forEach(function (item) {
			if (item && item.url) {
				try {
					URL.revokeObjectURL(item.url);
				} catch (ev) {}
			}
		});
	}

	function chipMarkup() {
		var markup = '';
		if (state.folder) {
			markup +=
				'<span class="tm-chip tm-chip-folder" title="' +
				escapeHtml(state.folder.path || state.folder.name) +
				'">' +
				iconSvg('folder') +
				'<button type="button" class="tm-chip-name" data-folder-open="1">' +
				escapeHtml(state.folder.name) +
				'</button>' +
				'<button type="button" class="tm-chip-x" data-folder-unpin="1" aria-label="' +
				escapeHtml(tr('cp.pin_unpin')) +
				'" title="' +
				escapeHtml(tr('cp.pin_unpin')) +
				'">' +
				iconSvg('x') +
				'</button></span>';
		}
		if (state.repos.length) {
			// Repo chips of the team chat: the name opens the picker, the status (after a push) opens details, and the
			// X removes them all.
			var GITHUB = window.NaotaTeamGithub,
				nameList = state.repos.map(function (resp) {
					return resp.full_name;
				});
			var stateKey = state.ghIcon && state.ghIcon.state ? 'gh.st_' + state.ghIcon.state : '';
			var removeLabel =
				nameList.length > 1
					? tr('gh.remove_all', { n: nameList.length })
					: tr('gh.remove_chat', { name: nameList[0] });
			markup +=
				'<span class="tm-chip tm-chip-gh' +
				(state.ghBusy ? ' is-busy' : '') +
				'" title="' +
				escapeHtml(tr('gh.chip_label', { names: nameList.join(', ') })) +
				'">' +
				githubLogo() +
				'<button type="button" class="tm-chip-name" data-gh-open="1">' +
				escapeHtml(GITHUB ? GITHUB.chipText(nameList, 18) : nameList[0]) +
				'</button>' +
				(stateKey
					? '<button type="button" class="tm-chip-st tm-gh-st" data-gh-status="1">' +
						escapeHtml(tr(stateKey)) +
						'</button>'
					: '') +
				'<button type="button" class="tm-chip-x" data-gh-remove="1" aria-label="' +
				escapeHtml(removeLabel) +
				'" title="' +
				escapeHtml(removeLabel) +
				'">' +
				iconSvg('x') +
				'</button></span>';
		}
		state.atts.forEach(function (item, idx) {
			markup +=
				'<span class="tm-chip' +
				(item.err ? ' is-err' : '') +
				(item.url ? ' has-thumb' : '') +
				'" data-att="' +
				idx +
				'">' +
				(item.url
					? '<img class="tm-chip-thumb" src="' + escapeHtml(item.url) + '" alt="">'
					: iconSvg(item.kind === 'image' ? 'image' : 'paperclip')) +
				'<span class="tm-chip-name">' +
				escapeHtml(item.name) +
				'</span>' +
				(item.busy
					? '<span class="tm-chip-st">' +
						escapeHtml(item.status || tr('teams.uploading')) +
						'</span>'
					: item.err
						? '<span class="tm-chip-st">' + escapeHtml(item.err) + '</span>'
						: '') +
				// Failed upload: resend the same file from the chip.
				(item.err && item.file
					? '<button type="button" class="tm-chip-x tm-chip-retry" data-att-retry="' +
						idx +
						'" aria-label="' +
						escapeHtml(tr('app.att_retry')) +
						'" title="' +
						escapeHtml(tr('app.att_retry')) +
						'">' +
						iconSvg('rotate-cw') +
						'</button>'
					: '') +
				'<button type="button" class="tm-chip-x" data-att-x="' +
				idx +
				'" aria-label="' +
				escapeHtml(tr('teams.attach_remove')) +
				'" title="' +
				escapeHtml(tr('teams.attach_remove')) +
				'">' +
				iconSvg('x') +
				'</button></span>';
		});
		return markup ? '<div class="tm-attach-chips">' + markup + '</div>' : '';
	}

	function currentSession() {
		return (state.team && state.team.session_id) || '';
	}

	function fetchFolder() {
		var sessId = currentSession();
		if (!sessId) return Promise.resolve();
		return fetch('/coding/session/' + qv(sessId) + '?brain=' + qv(currentBrain()), {
			credentials: 'same-origin',
		})
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (currentSession() !== sessId) return;
				state.folder = (data && data.folder) || null;
				renderComposer();
				if (state.side && state.tab === 'info') renderSide(true);
			})
			.catch(function () {})
			.then(fetchRepos);
	}

	// GitHub repos attached to the team chat (team-github.js). Work and Help steps edit them and Naota pushes
	// when a job finishes.
	function fetchRepos() {
		var sessId = currentSession(),
			GITHUB = window.NaotaTeamGithub;
		if (!sessId || !GITHUB) return Promise.resolve();
		return GITHUB.load(sessId, currentBrain()).then(function (data) {
			if (!data || currentSession() !== sessId) return;
			applyRepos(data);
		});
	}
	function applyRepos(data) {
		state.repos = (data && data.repos) || [];
		state.ghIcon = data && data.icon && data.icon.state ? data.icon : null;
		renderComposer();
		if (state.side && state.tab === 'info') renderSide(true);
	}
	function hideGithubPanel() {
		var popEl = document.querySelector('.tm-gh-pop');
		if (popEl) popEl.remove();
		document.removeEventListener('mousedown', onGithubOutside, true);
		document.removeEventListener('keydown', onGithubEscape, true);
	}
	// The (i) help opens its own popup (info-tip.js); reading it must not close the picker.
	function onGithubOutside(ev) {
		if (!(ev.target.closest && ev.target.closest('.tm-gh-pop, .info-pop, .info-pop-bg')))
			hideGithubPanel();
	}
	function onGithubEscape(ev) {
		if (ev.key === 'Escape') hideGithubPanel();
	}
	// The repo chip X detaches every repo, one request each. A repo holding unsaved work stays and the picker
	// opens on it asking to keep or force-remove.
	function unlinkTeamRepos() {
		var sessId = currentSession(),
			GITHUB = window.NaotaTeamGithub;
		if (!sessId || !GITHUB || !GITHUB.detach || state.ghBusy) return;
		state.ghBusy = true;
		renderComposer();
		state.repos
			.map(function (resp) {
				return resp.full_name;
			})
			.reduce(function (part, nameText) {
				return part.then(function (stopFn) {
					if (stopFn) return stopFn;
					return GITHUB.detach(sessId, currentBrain(), nameText, false).then(function (data) {
						return data && data.ok !== false ? null : { name: nameText, d: data || {} };
					});
				});
			}, Promise.resolve(null))
			.then(function (stopFn) {
				state.ghBusy = false;
				if (currentSession() !== sessId) return;
				renderComposer();
				return fetchRepos().then(function () {
					if (!stopFn || currentSession() !== sessId) return;
					if (stopFn.d.code === 'work_at_risk')
						showGithubPanel({ name: stopFn.name, risk: stopFn.d.risk, count: stopFn.d.count });
					else showNote(stopFn.d.error || tr('gh.err_net'));
				});
			});
	}
	function showGithubPanel(askItem) {
		var GITHUB = window.NaotaTeamGithub;
		var composerEl = state.el.querySelector('.tm-composer');
		if (!GITHUB || !composerEl || !state.team || !currentSession()) return;
		hideGithubPanel();
		hideFolderPanel();
		var popEl = document.createElement('div');
		popEl.className = 'cp-menu tm-folder-pop tm-gh-pop';
		positionAbovePlus(popEl, composerEl);
		popEl.innerHTML =
			'<div class="cp-mi cp-back">' +
			escapeHtml(tr('gh.menu')) +
			infoButton() +
			'</div>' +
			infoBlock(escapeHtml(tr('teams.gh_how'))) +
			'<div class="cp-sep"></div><div class="tm-gh-body"></div>';
		document.body.appendChild(popEl);
		var sessId = currentSession();
		GITHUB.panel(popEl.querySelector('.tm-gh-body'), {
			sid: function () {
				return currentSession() === sessId ? sessId : '';
			},
			brain: currentBrain,
			current: function () {
				return state.repos.map(function (it) {
					return it.full_name;
				});
			},
			changed: function (data) {
				if (currentSession() === sessId) applyRepos(data);
			},
			ask: askItem || null,
			close: hideGithubPanel,
			connections: function () {
				try {
					window.Alpine.store('nav').go('mcp');
				} catch (ev) {
					location.hash = '#p=mcp';
				}
			},
		});
		setTimeout(function () {
			document.addEventListener('mousedown', onGithubOutside, true);
			document.addEventListener('keydown', onGithubEscape, true);
		}, 0);
	}

	function pinFolderForTeam(part) {
		var sessId = currentSession();
		if (!sessId) return Promise.resolve('');
		var other = new FormData();
		other.append('path', part);
		other.append('brain', currentBrain());
		return fetch('/coding/session/' + qv(sessId) + '/pin', {
			method: 'POST',
			body: other,
			credentials: 'same-origin',
		})
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (!data || data.ok === false) return (data && data.error) || tr('cp.pin_failed');
				if (currentSession() === sessId) {
					state.folder = data.folder || null;
					renderComposer();
					if (state.side && state.tab === 'info') renderSide(true);
				}
				return '';
			})
			.catch(function () {
				return tr('teams.err_network');
			});
	}

	// Folder picker from the main chat (composer-folder.js) in a small popup above the team composer.
	function hideFolderPanel() {
		var popEl = document.querySelector('.tm-folder-pop');
		if (popEl) popEl.remove();
		document.removeEventListener('mousedown', onFolderOutside, true);
		document.removeEventListener('keydown', onFolderEscape, true);
	}
	function onFolderOutside(ev) {
		if (!(ev.target.closest && ev.target.closest('.tm-folder-pop'))) hideFolderPanel();
	}
	function onFolderEscape(ev) {
		if (ev.key === 'Escape') hideFolderPanel();
	}
	function showFolderPanel() {
		var folderPanelFor = window.NaotaPinnedFolder && window.NaotaPinnedFolder.panelFor;
		var composerEl = state.el.querySelector('.tm-composer');
		if (!folderPanelFor || !composerEl || !state.team) return;
		hideFolderPanel();
		var popEl = document.createElement('div');
		popEl.className = 'cp-menu tm-folder-pop';
		positionAbovePlus(popEl, composerEl);
		popEl.innerHTML =
			'<div class="cp-mi cp-back">' +
			escapeHtml(tr('cp.pin_folder')) +
			'</div><div class="cp-sep"></div><div class="tm-folder-body"></div>';
		document.body.appendChild(popEl);
		folderPanelFor({
			brain: currentBrain,
			current: function () {
				return state.folder;
			},
			pin: pinFolderForTeam,
			focus: function () {
				var idx = state.el.querySelector('.tm-input');
				if (idx) idx.focus();
			},
		})(popEl.querySelector('.tm-folder-body'), { close: hideFolderPanel });
		setTimeout(function () {
			document.addEventListener('mousedown', onFolderOutside, true);
			document.addEventListener('keydown', onFolderEscape, true);
		}, 0);
	}

	function fetchInfo() {
		var sessId = currentSession();
		if (!sessId) return Promise.resolve();
		return fetch('/sessions/' + qv(sessId) + '/assets?brain=' + qv(currentBrain()), {
			credentials: 'same-origin',
		})
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (currentSession() !== sessId) return;
				state.info = {
					files: (data && data.files) || [],
					links: (data && data.links) || [],
					counts: (data && data.counts) || null,
					err: data && data.ok === false ? data.error || '' : '',
				};
				// With the archive open, reload its page (a sent or removed file shows) but keep the search.
				if (state.side && state.tab === 'info') {
					if (state.assets) fetchAssets();
					else renderSide(true);
				}
			})
			.catch(function () {
				state.info = { files: [], links: [], err: tr('teams.err_network') };
				if (state.side && state.tab === 'info') renderSide(true);
			});
	}

	// A file already in the brain can join the team without re-uploading. state.infoFind keeps the query and
	// hits across panel redraws.
	var infoFindDelay = null;
	// /files/search rows where folders end with "/" (team-picker.js owns that rule; the fallback keeps files
	// only).
	function searchLines(itemList) {
		var PICK = tagPickerApi();
		return PICK && PICK.searchRows
			? PICK.searchRows(itemList)
			: (itemList || [])
					.filter(function (entryItem) {
						return entryItem.type !== 'dir';
					})
					.map(function (entryItem) {
						return { path: entryItem.path, name: entryItem.name };
					});
	}
	function infoFindLines() {
		var findState = state.infoFind;
		if (!findState || !String(findState.q || '').trim()) return '';
		if (findState.state === 'searching')
			return (
				'<p class="tm-sub" role="status">' + escapeHtml(tr('teams.pick.doc_searching')) + '</p>'
			);
		if (!(findState.items || []).length)
			return '<p class="tm-sub">' + escapeHtml(tr('teams.pick.doc_none')) + '</p>';
		var haveSet = {};
		((state.info && state.info.files) || []).forEach(function (fileObj) {
			haveSet[fileObj.path] = true;
		});
		return (
			'<ul class="tm-info-list tm-info-found">' +
			findState.items
				.map(function (entryItem, idx) {
					var isOn = !!haveSet[entryItem.path] || !!(findState.added || {})[entryItem.path];
					return (
						'<li><span>' +
						iconSvg(entryItem.dir ? 'folder' : 'file-text') +
						'<span title="' +
						escapeHtml(entryItem.path) +
						'">' +
						escapeHtml(entryItem.name) +
						'</span></span>' +
						'<button type="button" class="ws-btn" data-info-pick="' +
						idx +
						'"' +
						(isOn ? ' disabled' : '') +
						'>' +
						escapeHtml(tr(isOn ? 'teams.pick.doc_added' : 'teams.pick.doc_add')) +
						'</button></li>'
					);
				})
				.join('') +
			'</ul>'
		);
	}
	function renderInfoFind() {
		var boxEl = state.el && state.el.querySelector('.tm-info-fresults');
		if (boxEl) boxEl.innerHTML = infoFindLines();
	}
	function infoQuery(textVal) {
		var findState = (state.infoFind = state.infoFind || {
			q: '',
			items: [],
			state: 'idle',
			seq: 0,
			added: {},
		});
		findState.q = textVal;
		clearTimeout(infoFindDelay);
		var wordList = String(textVal || '').trim(),
			sequence = ++findState.seq;
		if (!wordList) {
			findState.items = [];
			findState.state = 'idle';
			renderInfoFind();
			return;
		}
		findState.state = 'searching';
		renderInfoFind();
		infoFindDelay = setTimeout(function () {
			// include_dirs lets a whole brain folder join as one document.
			request('GET', '/files/search?mode=name&include_dirs=true&limit=20&q=' + qv(wordList))
				.then(
					function (resp) {
						return resp.code === 200 ? resp.j.items || [] : [];
					},
					function () {
						return [];
					},
				)
				.then(function (itemList) {
					if (state.infoFind !== findState || findState.seq !== sequence) return;
					findState.items = searchLines(itemList);
					findState.state = 'done';
					renderInfoFind();
				});
		}, 280);
	}
	function infoChoice(idx) {
		var findState = state.infoFind,
			entryItem = findState && (findState.items || [])[idx];
		if (!entryItem || !state.team) return;
		findState.added[entryItem.path] = true;
		renderInfoFind();
		request('POST', teamPath('/files'), {
			attachments: [{ brain_path: entryItem.path, name: entryItem.name }],
		}).then(
			function (resp) {
				if (resp.code !== 200) {
					delete findState.added[entryItem.path];
					showNote((resp.j && resp.j.error) || tr('teams.attach_err'));
					renderInfoFind();
				}
				fetchInfo();
			},
			function () {
				delete findState.added[entryItem.path];
				showNote(tr('teams.err_network'));
				renderInfoFind();
			},
		);
	}

	function postAsset(pathText, formEl) {
		var sessId = currentSession();
		if (!sessId) return Promise.resolve();
		return fetch('/sessions/' + qv(sessId) + '/assets' + pathText, {
			method: 'POST',
			body: formEl || new FormData(),
			credentials: 'same-origin',
		})
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (data && data.ok === false) showNote(data.error || tr('teams.err_generic'));
				return fetchInfo();
			})
			.catch(function () {
				showNote(tr('teams.err_network'));
			});
	}

	function saveTeamLink() {
		var field = state.el.querySelector('.tm-info-link');
		var urlText = field ? field.value.trim() : '';
		if (!urlText) {
			if (field) field.focus();
			return;
		}
		if (!/^https?:\/\//i.test(urlText)) urlText = 'https://' + urlText;
		var fileObj = new FormData();
		fileObj.append('url', urlText);
		fileObj.append('label', '');
		postAsset('/links', fileObj);
	}

	function uploadTeamDocs(fileList) {
		if (!fileList.length || !state.team) return;
		showNote(tr('teams.uploading'));
		Promise.all(
			fileList.slice(0, 10).map(function (fileObj) {
				return uploadFn(fileObj)
					.then(function (resp) {
						return resp.code === 200 && resp.j.staged
							? { path: resp.j.staged, name: fileObj.name }
							: null;
					})
					.catch(function () {
						return null;
					});
			}),
		).then(function (received) {
			var attachments = received.filter(Boolean);
			if (!attachments.length) {
				showNote(tr('teams.attach_err'));
				return;
			}
			return request('POST', teamPath('/files'), { attachments: attachments }).then(
				function (resp) {
					showNote(resp.code === 200 ? '' : (resp.j && resp.j.error) || tr('teams.attach_err'));
					fetchInfo();
				},
			);
		});
	}

	// One line describing a team document, read by every member turn. Naota writes it (naota_project team=...)
	// and the owner edits it with the pencil. Only documents with an id can be described.
	function describeLine(it) {
		return it.description
			? '<span class="tm-info-desc">' + escapeHtml(it.description) + '</span>'
			: '';
	}
	function describeBtn(it, kindName) {
		if (!(it.manual && it.id)) return '';
		return (
			'<button type="button" class="tm-chip-x' +
			(it.description ? ' on' : '') +
			'" data-info-desc="' +
			kindName +
			'" data-ref="' +
			escapeHtml(kindName === 'link' ? it.url : it.path) +
			'" data-desc="' +
			escapeHtml(it.description || '') +
			'" aria-label="' +
			escapeHtml(tr('teams.info_desc')) +
			'" title="' +
			escapeHtml(tr('teams.info_desc')) +
			'">' +
			iconSvg('pencil') +
			'</button>'
		);
	}
	// Uses the roomy text-edit-dialog.js editor, with prompt() as fallback when that script is missing.
	function explainDoc(kindName, refVal, oldVal) {
		var sendFn = function (textVal) {
			var fileObj = new FormData();
			fileObj.append('kind', kindName);
			fileObj.append('ref', refVal);
			fileObj.append('description', textVal);
			return postAsset('/describe', fileObj);
		};
		var TEXT_EDIT = window.NaotaTextEdit;
		if (TEXT_EDIT && TEXT_EDIT.open) {
			return TEXT_EDIT.open({
				title: tr('teams.info_desc'),
				value: oldVal || '',
				max: 200,
				placeholder: tr('proj.desc_ph'),
				hint: String(refVal || '')
					.split('/')
					.pop(),
				allowEmpty: true,
				save: function (textVal) {
					return Promise.resolve(sendFn(textVal)).then(function () {
						return '';
					});
				},
			});
		}
		var textVal = window.prompt(tr('teams.info_desc_q'), oldVal || '');
		if (textVal == null || textVal.trim() === (oldVal || '')) return;
		return sendFn(textVal.trim());
	}

	// ---- short lists on Info, full archive ---- Info shows the newest few per kind with "See all"; the
	// archive opens in the same panel with three tabs, search, day grouping and a pager. It pages from the
	// server (GET /sessions/{id}/assets?kind=...), so it reaches every file, not just the 200 the panel
	// receives.
	var PREVIEW = { image: 6, file: 3, link: 3 };
	var ASSET_PER_PAGE = { image: 24, file: 20, link: 20 };
	var ASSET_KIND_LIST = ['image', 'file', 'link'];
	var ASSET_TAB_KEYS = {
		image: 'teams.storage_tab_images',
		file: 'teams.storage_tab_files',
		link: 'teams.storage_tab_links',
	};
	var ASSET_EMPTY_KEYS = {
		image: 'teams.info_no_images',
		file: 'teams.info_no_files',
		link: 'teams.info_no_links',
	};
	// Coloured tile per file family; the tile shows the extension.
	var ACCEPT_FILE_TYPES = {
		pdf: 'pdf',
		doc: 'doc',
		docx: 'doc',
		txt: 'doc',
		md: 'doc',
		rtf: 'doc',
		odt: 'doc',
		pages: 'doc',
		xls: 'sheet',
		xlsx: 'sheet',
		csv: 'sheet',
		ods: 'sheet',
		numbers: 'sheet',
		ppt: 'slide',
		pptx: 'slide',
		key: 'slide',
		zip: 'zip',
		rar: 'zip',
		'7z': 'zip',
		tar: 'zip',
		gz: 'zip',
		mp3: 'media',
		wav: 'media',
		m4a: 'media',
		ogg: 'media',
		flac: 'media',
		mp4: 'media',
		mov: 'media',
		webm: 'media',
		mkv: 'media',
		html: 'code',
		htm: 'code',
		js: 'code',
		ts: 'code',
		py: 'code',
		json: 'code',
		css: 'code',
		sh: 'code',
		yml: 'code',
		yaml: 'code',
		xml: 'code',
	};

	function extOf(nameText) {
		var msg = /\.([a-z0-9]{1,5})$/i.exec(String(nameText || ''));
		return msg ? msg[1].toLowerCase() : '';
	}
	function uiLanguage() {
		return (
			(typeof document !== 'undefined' &&
				document.documentElement &&
				document.documentElement.lang) ||
			'vi'
		);
	}
	// Size like "95,7 KB" using the UI language's decimal mark.
	function sizeText(cnt) {
		cnt = Number(cnt) || 0;
		if (cnt <= 0) return '';
		var unitList = ['B', 'KB', 'MB', 'GB'],
			idx = 0;
		while (cnt >= 1024 && idx < unitList.length - 1) {
			cnt /= 1024;
			idx++;
		}
		var numVal;
		try {
			numVal = cnt.toLocaleString(uiLanguage(), { maximumFractionDigits: idx ? 1 : 0 });
		} catch (ev) {
			numVal = String(Math.round(cnt * 10) / 10);
		}
		return numVal + ' ' + unitList[idx];
	}
	// Day heading in the archive: Today, Yesterday, or a date with the year only when it differs.
	function dayLabel(seconds) {
		if (!seconds) return tr('teams.storage_undated');
		var data = new Date(Number(seconds) * 1000),
			cnt = new Date(),
			yVal = new Date(cnt.getFullYear(), cnt.getMonth(), cnt.getDate() - 1);
		if (data.toDateString() === cnt.toDateString()) return tr('teams.storage_today');
		if (data.toDateString() === yVal.toDateString()) return tr('teams.storage_yesterday');
		// Month as a number in Vietnamese ("tháng 10"), short name elsewhere ("Oct 5").
		var msg = String(data.getMonth() + 1);
		if (!/^vi/i.test(uiLanguage())) {
			try {
				msg = data.toLocaleDateString(uiLanguage(), { month: 'short' });
			} catch (ev) {
				// keep the number
			}
		}
		return tr(
			data.getFullYear() === cnt.getFullYear() ? 'teams.storage_day' : 'teams.storage_day_year',
			{ d: data.getDate(), m: msg, y: data.getFullYear() },
		);
	}
	// Month heading for pictures, with the year only when it differs.
	function monthLabel(seconds) {
		if (!seconds) return tr('teams.storage_undated');
		var data = new Date(Number(seconds) * 1000),
			msg = String(data.getMonth() + 1);
		if (!/^vi/i.test(uiLanguage())) {
			try {
				msg = data.toLocaleDateString(uiLanguage(), { month: 'long' });
			} catch (ev) {
				// keep the number
			}
		}
		return tr(
			data.getFullYear() === new Date().getFullYear()
				? 'teams.storage_month'
				: 'teams.storage_month_year',
			{ m: msg, y: data.getFullYear() },
		);
	}
	// Splits a page into days (files, links) or months (pictures), newest first as served.
	function byDay(itemList, monthList) {
		var result = [],
			current = null;
		(itemList || []).forEach(function (it) {
			var data = it.ts ? new Date(Number(it.ts) * 1000) : null;
			var keyName = !data
				? ''
				: monthList
					? data.getFullYear() + '-' + data.getMonth()
					: data.toDateString();
			if (!current || current.key !== keyName) {
				current = {
					key: keyName,
					label: monthList ? monthLabel(it.ts) : dayLabel(it.ts),
					items: [],
				};
				result.push(current);
			}
			current.items.push(it);
		});
		return result;
	}
	// Unnamed link: strip "https://" and "www." so pages of one site stay distinguishable.
	function prettyUrl(urlText) {
		return String(urlText || '')
			.replace(/^[a-z][a-z0-9+.-]*:\/\//i, '')
			.replace(/^www\./i, '')
			.replace(/\/$/, '');
	}
	function sortNewest(listEl) {
		return (listEl || []).slice().sort(function (item, other) {
			return (Number(other.ts) || 0) - (Number(item.ts) || 0);
		});
	}
	function hostnameOf(urlText) {
		var msg = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]+)/i.exec(String(urlText || ''));
		return msg ? msg[1].replace(/^www\./i, '') : '';
	}

	// One file row shared by Info and the archive: extension tile, name, size (plus day on Info), description,
	// then pencil and X for team documents.
	function fileRowHtml(fileObj, withDayLabel) {
		var whereVal = fileObj.brain_path || fileObj.path;
		var extension = extOf(fileObj.name || fileObj.label || whereVal);
		var tileEl = fileObj.dir
			? '<span class="tm-as-type" data-ft="dir">' + iconSvg('folder') + '</span>'
			: '<span class="tm-as-type" data-ft="' +
				(ACCEPT_FILE_TYPES[extension] || 'other') +
				'"' +
				(extension.length > 3 ? ' data-long="1"' : '') +
				'>' +
				escapeHtml((extension || '?').toUpperCase()) +
				'</span>';
		var metaObj = [];
		if (fileObj.size) metaObj.push(escapeHtml(sizeText(fileObj.size)));
		if (fileObj.exists === false)
			metaObj.push(
				'<span class="tm-as-gone">' +
					iconSvg('circle-alert') +
					escapeHtml(tr('teams.storage_gone')) +
					'</span>',
			);
		if (withDayLabel && fileObj.ts) metaObj.push(escapeHtml(shortTime(fileObj.ts)));
		// Folder documents open on the Files page; there is no raw file. It is a <button> because the page click
		// handler only looks at buttons.
		var nameText = fileObj.dir
			? '<button type="button" class="tm-info-dir tm-as-name" data-info-open-dir="' +
				escapeHtml(whereVal) +
				'" title="' +
				escapeHtml(whereVal) +
				'"><span>' +
				escapeHtml(fileObj.label || fileObj.name) +
				'</span></button>'
			: '<a class="tm-as-name" href="' +
				escapeHtml(fileRawUrl(whereVal)) +
				'" target="_blank" rel="noopener" title="' +
				escapeHtml(whereVal) +
				'"><span>' +
				escapeHtml(fileObj.label || fileObj.name) +
				'</span></a>';
		return (
			'<li class="tm-as-row">' +
			tileEl +
			'<span class="tm-as-main">' +
			nameText +
			(metaObj.length
				? '<span class="tm-as-meta">' + metaObj.join('<span class="tm-as-dot">·</span>') + '</span>'
				: '') +
			describeLine(fileObj) +
			'</span>' +
			describeBtn(fileObj, 'file') +
			(fileObj.manual && fileObj.id
				? '<button type="button" class="tm-chip-x" data-info-del-file="' +
					escapeHtml(fileObj.id) +
					'" aria-label="' +
					escapeHtml(tr('teams.info_remove')) +
					'" title="' +
					escapeHtml(tr('teams.info_remove')) +
					'">' +
					iconSvg('x') +
					'</button>'
				: '') +
			'</li>'
		);
	}

	// Link row: name (or address without the scheme), the site when it has a name, and the day on Info.
	function linkRowHtml(ln, withDayLabel) {
		var hostEl = hostnameOf(ln.url);
		var metaObj = [];
		if (hostEl && ln.label) metaObj.push(escapeHtml(hostEl));
		if (withDayLabel && ln.ts) metaObj.push(escapeHtml(shortTime(ln.ts)));
		return (
			'<li class="tm-as-row"><span class="tm-as-type" data-ft="link">' +
			iconSvg('globe') +
			'</span><span class="tm-as-main">' +
			'<a class="tm-as-name" href="' +
			escapeHtml(ln.url) +
			'" target="_blank" rel="noopener" title="' +
			escapeHtml(ln.url) +
			'"><span>' +
			escapeHtml(ln.label || prettyUrl(ln.url)) +
			'</span></a>' +
			(metaObj.length
				? '<span class="tm-as-meta">' + metaObj.join('<span class="tm-as-dot">·</span>') + '</span>'
				: '') +
			describeLine(ln) +
			'</span>' +
			describeBtn(ln, 'link') +
			(ln.manual && ln.id
				? '<button type="button" class="tm-chip-x" data-info-del-link="' +
					escapeHtml(ln.id) +
					'" aria-label="' +
					escapeHtml(tr('teams.info_remove')) +
					'" title="' +
					escapeHtml(tr('teams.info_remove')) +
					'">' +
					iconSvg('x') +
					'</button>'
				: '') +
			'</li>'
		);
	}

	function imageTileMarkup(fileObj) {
		var srcVal = fileRawUrl(fileObj.brain_path || fileObj.path);
		return (
			'<a class="nt-img-link" href="' +
			escapeHtml(srcVal) +
			'" data-img-ten="' +
			escapeHtml(fileObj.name) +
			'" target="_blank" rel="noopener" title="' +
			escapeHtml(fileObj.name) +
			'"><img src="' +
			escapeHtml(srcVal) +
			'" alt="" loading="lazy" onerror="ntImgGone(this)"></a>'
		);
	}

	// "See all" appears only when the list holds more than it shows.
	function seeAllHtml(kindName, totalVal) {
		if (totalVal <= PREVIEW[kindName]) return '';
		return (
			'<button type="button" class="ws-btn tm-info-all" data-as-open="' +
			kindName +
			'">' +
			escapeHtml(tr('teams.storage_see_all')) +
			'</button>'
		);
	}

	// Archive view: back row, three tabs with totals, search, pager, then one page grouped by day.
	function assetsHtml(assetView, tally) {
		tally = tally || {};
		var tabList = ASSET_KIND_LIST.map(function (key) {
			var cnt = key === 'image' ? tally.images : key === 'file' ? tally.files : tally.links;
			return (
				'<button type="button" class="tm-tab" role="tab" data-as-kind="' +
				key +
				'" aria-selected="' +
				(assetView.kind === key ? 'true' : 'false') +
				'"><span>' +
				escapeHtml(tr(ASSET_TAB_KEYS[key])) +
				'</span>' +
				(cnt ? '<span class="tm-tab-n">' + cnt + '</span>' : '') +
				'</button>'
			);
		}).join('');
		var placeholder = tr(
			assetView.kind === 'image'
				? 'teams.storage_search_images'
				: assetView.kind === 'link'
					? 'teams.storage_search_links'
					: 'teams.storage_search_files',
		);
		return (
			'<div class="tm-as"><div class="tm-as-head">' +
			'<button type="button" class="tm-as-back" data-as-back="1" aria-label="' +
			escapeHtml(tr('teams.storage_back')) +
			'" title="' +
			escapeHtml(tr('teams.storage_back')) +
			'">' +
			iconSvg('chevron-left') +
			'<span>' +
			escapeHtml(tr('teams.storage_title')) +
			'</span></button>' +
			'<div class="tm-as-tabs" role="tablist">' +
			tabList +
			'</div>' +
			'<div class="tm-as-tools"><label class="tm-jb-search tm-as-search">' +
			iconSvg('search') +
			'<input type="search" class="tm-as-q" value="' +
			escapeHtml(assetView.q || '') +
			'" placeholder="' +
			escapeHtml(placeholder) +
			'" aria-label="' +
			escapeHtml(placeholder) +
			'" enterkeyhint="search"></label>' +
			'<span class="tm-as-pg">' +
			assetPagerMarkup(assetView) +
			'</span></div></div>' +
			// data-lb-scope lets the viewer page through every picture on this page across days.
			'<div class="tm-as-body" data-lb-scope="1">' +
			assetsBodyHtml(assetView) +
			'</div></div>'
		);
	}

	function assetPagerMarkup(assetView) {
		return assetView.total
			? pagerMarkup('assets', assetView.page || 0, assetView.total, ASSET_PER_PAGE[assetView.kind])
			: '';
	}

	function assetsBodyHtml(assetView) {
		if (assetView.state === 'error')
			return '<p class="tm-sub">' + escapeHtml(assetView.err || tr('teams.err_network')) + '</p>';
		if (!assetView.items)
			return '<p class="tm-sub pg-loading">' + escapeHtml(tr('common.loading')) + '</p>';
		if (!assetView.items.length)
			return (
				'<p class="tm-sub tm-as-empty">' +
				escapeHtml(
					tr(
						String(assetView.q || '').trim()
							? 'teams.storage_no_match'
							: ASSET_EMPTY_KEYS[assetView.kind],
					),
				) +
				'</p>'
			);
		return byDay(assetView.items, assetView.kind === 'image')
			.map(function (grp) {
				var rowList =
					assetView.kind === 'image'
						? '<div class="tm-as-imgs">' + grp.items.map(imageTileMarkup).join('') + '</div>'
						: '<ul class="tm-info-list tm-as-list">' +
							grp.items
								.map(function (it) {
									return assetView.kind === 'link' ? linkRowHtml(it) : fileRowHtml(it);
								})
								.join('') +
							'</ul>';
				return (
					'<section class="tm-as-day"><h5>' +
					escapeHtml(grp.label) +
					'</h5>' +
					rowList +
					'</section>'
				);
			})
			.join('');
	}

	// Open the archive on a tab or switch tabs: back to page one, search kept while open.
	function showAssets(kindName) {
		if (ASSET_KIND_LIST.indexOf(kindName) < 0) kindName = 'file';
		var bodyEl = state.el && state.el.querySelector('.tm-side-body');
		var kept = state.assets ? state.assets.infoTop : bodyEl ? bodyEl.scrollTop : 0;
		state.assets = {
			kind: kindName,
			q: state.assets ? state.assets.q : '',
			page: 0,
			items: null,
			total: 0,
			state: 'loading',
			seq: 0,
			infoTop: kept,
		};
		renderSide(true);
		var nbVal = state.el && state.el.querySelector('.tm-side-body');
		if (nbVal) nbVal.scrollTop = 0;
		fetchAssets();
	}

	function closeAssetView() {
		var topVal = state.assets ? state.assets.infoTop : 0;
		state.assets = null;
		clearTimeout(assetSearchTimer);
		renderSide(true);
		var nbVal = state.el && state.el.querySelector('.tm-side-body');
		if (nbVal) nbVal.scrollTop = topVal || 0;
		var goBack = state.el && state.el.querySelector('.tm-info-all');
		if (goBack && typeof goBack.focus === 'function') {
			try {
				goBack.focus({ preventScroll: true });
			} catch (ev) {
				// older browsers
			}
		}
	}

	var assetSearchTimer = null;
	function fetchAssets() {
		var assetView = state.assets,
			sessId = currentSession();
		if (!assetView || !sessId) return Promise.resolve();
		var sequence = (assetView.seq = (assetView.seq || 0) + 1);
		var perPage = ASSET_PER_PAGE[assetView.kind];
		var urlText =
			'/sessions/' +
			qv(sessId) +
			'/assets?brain=' +
			qv(currentBrain()) +
			'&kind=' +
			qv(assetView.kind) +
			'&q=' +
			qv(String(assetView.q || '').trim()) +
			'&offset=' +
			(assetView.page || 0) * perPage +
			'&limit=' +
			perPage;
		return fetch(urlText, { credentials: 'same-origin' })
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (state.assets !== assetView || assetView.seq !== sequence || currentSession() !== sessId)
					return;
				if (!data || data.ok === false || !Array.isArray(data.items)) {
					assetView.state = 'error';
					assetView.err = (data && data.error) || '';
					renderAssets();
					return;
				}
				// Rows removed on the last page: step back to the new last page.
				if (!data.items.length && assetView.page > 0 && data.total > 0) {
					assetView.page = Math.ceil(data.total / perPage) - 1;
					return fetchAssets();
				}
				assetView.items = data.items;
				assetView.total = data.total || 0;
				assetView.state = 'done';
				assetView.err = '';
				renderAssets();
			})
			.catch(function () {
				if (state.assets !== assetView || assetView.seq !== sequence) return;
				assetView.state = 'error';
				assetView.err = tr('teams.err_network');
				renderAssets();
			});
	}

	// Redraw rows, pager and totals in place; the search box stays so focus and phone keyboard remain.
	function renderAssets() {
		var assetView = state.assets,
			sidePanel = state.el && state.el.querySelector('.tm-side');
		var boxEl = sidePanel && sidePanel.querySelector('.tm-as');
		if (!assetView || !boxEl || !(state.side && state.tab === 'info')) {
			if (state.side && state.tab === 'info') renderSide(true);
			return;
		}
		boxEl.querySelector('.tm-as-body').innerHTML = assetsBodyHtml(assetView);
		boxEl.querySelector('.tm-as-pg').innerHTML = assetPagerMarkup(assetView);
		var ctr = (state.info && state.info.counts) || {};
		Array.prototype.forEach.call(boxEl.querySelectorAll('[data-as-kind]'), function (other) {
			var key = other.getAttribute('data-as-kind'),
				cnt = key === 'image' ? ctr.images : key === 'file' ? ctr.files : ctr.links;
			if (key === assetView.kind && !String(assetView.q || '').trim()) cnt = assetView.total; // the freshly read total is authoritative
			var spanEl = other.querySelector('.tm-tab-n');
			if (cnt && !spanEl)
				other.insertAdjacentHTML('beforeend', '<span class="tm-tab-n">' + cnt + '</span>');
			else if (spanEl && cnt) spanEl.textContent = cnt;
			else if (spanEl) spanEl.parentNode.removeChild(spanEl);
		});
	}

	function assetQuery(textVal) {
		var assetView = state.assets;
		if (!assetView) return;
		assetView.q = textVal;
		assetView.page = 0;
		clearTimeout(assetSearchTimer);
		assetSearchTimer = setTimeout(fetchAssets, 280);
	}

	function assetPageNo(folder) {
		var assetView = state.assets;
		if (!assetView) return;
		var pageCount = Math.max(1, Math.ceil((assetView.total || 0) / ASSET_PER_PAGE[assetView.kind]));
		var nextVal = Math.min(Math.max(0, (assetView.page || 0) + folder), pageCount - 1);
		if (nextVal === assetView.page) return;
		assetView.page = nextVal;
		fetchAssets().then(function () {
			var nbVal = state.el && state.el.querySelector('.tm-side-body');
			if (nbVal) nbVal.scrollTop = 0;
		});
	}

	// Info panel: members, working folder, then pictures, files and links shared in the team.
	function infoTabMarkup(tm) {
		if (!tm) return '';
		var INFO = state.info;
		var memberList = (tm.members || []).filter(function (msg) {
			return msg.status !== 'left';
		});
		// description goes into the (i) beside the name to keep the head short
		var markup =
			'<div class="tm-info-head">' +
			teamAvatarHtml(tm, 64) +
			'<div class="tm-info-name"><span class="tm-info-title"><strong>' +
			escapeHtml(tm.name) +
			'</strong>' +
			(tm.description ? infoButton() : '') +
			'</span>' +
			(tm.description ? infoBlock(escapeHtml(tm.description).replace(/\n/g, '<br>')) : '') +
			'</div></div>';
		markup +=
			'<section class="tm-info-sec"><h4>' +
			escapeHtml(tr('teams.info_members', { n: memberList.length + 1 })) +
			'</h4><ul class="tm-info-members">' +
			// The empty slot for the private-chat button keeps both badges aligned.
			'<li>' +
			avatarMarkup(tr('teams.you')) +
			'<span>' +
			escapeHtml(tr('teams.you')) +
			'</span><span class="tm-info-badge tm-info-lead">' +
			escapeHtml(tr('teams.lead_badge')) +
			'</span><span class="tm-bar-x tm-info-chat tm-info-gap" aria-hidden="true"></span></li>' +
			memberList
				.map(function (msg) {
					return (
						'<li>' +
						agentAvatarMarkup(msg, 28) +
						'<span>' +
						escapeHtml(msg.name || msg.slug) +
						'</span>' +
						(msg.agent_key && msg.agent_key === tm.leader_key
							? '<span class="tm-info-badge">' + escapeHtml(tr('teams.leader_badge')) + '</span>'
							: '') +
						(msg.slug
							? '<button type="button" class="tm-bar-x tm-info-chat" data-agent-chat="' +
								escapeHtml(msg.slug) +
								'" aria-label="' +
								escapeHtml(tr('teams.chat_private')) +
								'" title="' +
								escapeHtml(tr('teams.chat_private')) +
								'">' +
								iconSvg('message-circle') +
								'</button>'
							: '') +
						'</li>'
					);
				})
				.join('') +
			'</ul></section>';
		markup +=
			'<section class="tm-info-sec"><h4>' +
			escapeHtml(tr('teams.info_folder')) +
			'</h4>' +
			(state.folder
				? '<div class="tm-info-row">' +
					iconSvg('folder') +
					'<span class="tm-info-grow" title="' +
					escapeHtml(state.folder.path) +
					'">' +
					escapeHtml(state.folder.name) +
					'</span><button type="button" class="ws-btn" data-folder-open="1">' +
					escapeHtml(tr('teams.change')) +
					'</button></div>'
				: '<button type="button" class="ws-btn" data-folder-open="1">' +
					iconSvg('folder') +
					' ' +
					escapeHtml(tr('cp.pin_folder')) +
					'</button>') +
			'</section>';
		markup +=
			'<section class="tm-info-sec"><h4>' +
			escapeHtml(tr('gh.menu')) +
			'</h4>' +
			(state.repos.length
				? state.repos
						.map(function (resp) {
							return (
								'<div class="tm-info-row">' +
								githubLogo() +
								'<span class="tm-info-grow" title="' +
								escapeHtml(resp.worktree || resp.full_name) +
								'">' +
								escapeHtml(resp.full_name) +
								(resp.branch
									? ' <span class="tm-sub">' + escapeHtml(resp.branch) + '</span>'
									: '') +
								'</span></div>'
							);
						})
						.join('') +
					'<button type="button" class="ws-btn" data-gh-open="1">' +
					escapeHtml(tr('teams.change')) +
					'</button>'
				: '<button type="button" class="ws-btn" data-gh-open="1">' +
					githubLogo() +
					' ' +
					escapeHtml(tr('teams.gh_attach')) +
					'</button>') +
			'</section>';
		if (!INFO)
			return markup + '<p class="tm-sub pg-loading">' + escapeHtml(tr('common.loading')) + '</p>';
		var imageList = sortNewest(
			INFO.files.filter(function (fileObj) {
				return fileObj.image;
			}),
		);
		var docList = sortNewest(
			INFO.files.filter(function (fileObj) {
				return !fileObj.image;
			}),
		);
		var linkList = sortNewest(INFO.links);
		// Real totals (the server only sends the newest 200 per list); older servers fall back to lengths.
		var ctr = INFO.counts || {
			images: imageList.length,
			files: docList.length,
			links: linkList.length,
		};
		if (ctr.images) {
			markup +=
				'<section class="tm-info-sec"><h4>' +
				escapeHtml(tr('teams.info_images', { n: ctr.images })) +
				'</h4><div class="tm-info-imgs">' +
				imageList.slice(0, PREVIEW.image).map(imageTileMarkup).join('') +
				'</div>' +
				seeAllHtml('image', ctr.images) +
				'</section>';
		}
		// the (i) by each heading explains access and sources; empty lines stay short
		markup +=
			'<section class="tm-info-sec"><div class="tm-info-sechead"><h4>' +
			escapeHtml(tr('teams.info_files', { n: ctr.files })) +
			infoButton() +
			'</h4>' +
			'<button type="button" class="ws-btn" data-info-add-file="1">' +
			iconSvg('plus') +
			' ' +
			escapeHtml(tr('teams.info_add_file')) +
			'</button></div>' +
			infoBlock(escapeHtml(tr('teams.info_files_help'))) +
			'<div class="tm-info-addlink"><input type="search" class="tm-info-fsearch" value="' +
			escapeHtml((state.infoFind && state.infoFind.q) || '') +
			'" placeholder="' +
			escapeHtml(tr('teams.pick.doc_search_ph')) +
			'" aria-label="' +
			escapeHtml(tr('teams.pick.doc_search_ph')) +
			'"></div>' +
			'<div class="tm-info-fresults">' +
			infoFindLines() +
			'</div>' +
			(docList.length
				? '<ul class="tm-info-list tm-as-list">' +
					docList
						.slice(0, PREVIEW.file)
						.map(function (fileObj) {
							return fileRowHtml(fileObj, true);
						})
						.join('') +
					'</ul>' +
					seeAllHtml('file', ctr.files)
				: '<p class="tm-sub">' + escapeHtml(tr('teams.info_no_files')) + '</p>') +
			'</section>';
		markup +=
			'<section class="tm-info-sec"><h4>' +
			escapeHtml(tr('teams.info_links', { n: ctr.links })) +
			infoButton() +
			'</h4>' +
			infoBlock(escapeHtml(tr('teams.info_links_help'))) +
			'<div class="tm-info-addlink"><input type="url" class="tm-info-link" placeholder="' +
			escapeHtml(tr('teams.info_link_ph')) +
			'">' +
			'<button type="button" class="ws-btn" data-info-add-link="1">' +
			escapeHtml(tr('teams.info_add')) +
			'</button></div>' +
			(linkList.length
				? '<ul class="tm-info-list tm-as-list">' +
					linkList
						.slice(0, PREVIEW.link)
						.map(function (ln) {
							return linkRowHtml(ln, true);
						})
						.join('') +
					'</ul>' +
					seeAllHtml('link', ctr.links)
				: '<p class="tm-sub">' + escapeHtml(tr('teams.info_no_links')) + '</p>') +
			'</section>';
		if (INFO.err) markup += '<p class="tm-sub">' + escapeHtml(INFO.err) + '</p>';
		return markup;
	}

	// ---- approval reply box ---- Opens the reply box of card `ident` (falsy closes), optionally quoting a
	// line in a given mode.
	function approvalOpenSet(ident, quoteObj, modeVal) {
		if (ident !== APPROVAL_DRAFT.id) APPROVAL_DRAFT.draft = '';
		else keepApprovalDraft();
		APPROVAL_DRAFT.id = ident || '';
		APPROVAL_DRAFT.quote = quoteObj === undefined ? -1 : quoteObj;
		if (modeVal) APPROVAL_DRAFT.mode = modeVal;
		else if (!ident) APPROVAL_DRAFT.mode = 'ask';
		renderMessages(false);
		restoreApprovalDraft(!!ident);
	}

	function approvalBox() {
		return APPROVAL_DRAFT.id && state.el
			? state.el.querySelector('.tm-ap-rp[data-ap-rp="' + APPROVAL_DRAFT.id + '"]')
			: null;
	}
	function keepApprovalDraft() {
		var boxEl = approvalBox(),
			areaEl = boxEl && boxEl.querySelector('.tm-ap-ta');
		if (areaEl) APPROVAL_DRAFT.draft = areaEl.value;
	}
	// After a redraw restore the typed words, and the caret when the box had focus.
	function restoreApprovalDraft(focusEl) {
		var boxEl = approvalBox(),
			areaEl = boxEl && boxEl.querySelector('.tm-ap-ta');
		if (!areaEl) return;
		if (!areaEl.value && APPROVAL_DRAFT.draft) areaEl.value = APPROVAL_DRAFT.draft;
		if (
			focusEl &&
			!(
				typeof matchMedia === 'function' &&
				matchMedia('(pointer: coarse)').matches &&
				!areaEl.value
			)
		) {
			try {
				areaEl.focus();
				areaEl.setSelectionRange(areaEl.value.length, areaEl.value.length);
			} catch (ev) {}
		}
	}

	// Approve, Change or Reject via POST .../approvals/{id}/decide. One key per decision per tab, so a retry
	// after a lost connection replays the same answer; another tab gets "already decided".
	function decideApproval(button, approvalId, revision, decimals, noteEl) {
		state.apKeys = state.apKeys || {};
		var subKey = approvalId + '|' + decimals;
		var dayKey =
			state.apKeys[subKey] ||
			(state.apKeys[subKey] =
				'ap-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10));
		button.disabled = true;
		return request('POST', teamPath('/approvals/' + qv(approvalId) + '/decide'), {
			decision: decimals,
			note: (noteEl || '').trim(),
			decision_key: dayKey,
			expected_rev: revision ? Number(revision) : null,
		})
			.then(function (resp) {
				button.disabled = false;
				if (resp.code !== 200) {
					showError(resp);
					return;
				}
				if (APPROVAL_DRAFT.id === approvalId) {
					APPROVAL_DRAFT.id = '';
					APPROVAL_DRAFT.draft = '';
					APPROVAL_DRAFT.quote = -1;
					APPROVAL_DRAFT.mode = 'ask';
				}
				fetchMessages(false);
				fetchQueue();
			})
			.catch(function () {
				button.disabled = false;
				showNote(tr('teams.err_network'));
			});
	}

	// Card owning a reply box, from the loaded messages.
	function approvalOfMsg(approvalId) {
		for (var idx = (state.msgs || []).length - 1; idx >= 0; idx--) {
			var item = (state.msgs[idx].meta || {}).approval || null;
			if (item && item.approval_id === approvalId) return item;
		}
		return null;
	}

	// Send from the reply box. Ask: a chat message quoting the card (or the chosen line) calling the requester;
	// the card keeps waiting. Change / Reject: the decision with the words as its note.
	function sendApproval(button, data) {
		var boxEl = button.closest('.tm-ap-rp'),
			areaEl = boxEl && boxEl.querySelector('.tm-ap-ta');
		var wordList = areaEl ? areaEl.value.trim() : '';
		if (!wordList) {
			if (areaEl) areaEl.focus();
			showNote(tr('teams.ap.need_words'));
			return;
		}
		if (data.apSend !== 'ask')
			return decideApproval(button, data.ap, data.apRev, data.apSend, wordList);
		var approval = approvalOfMsg(data.ap);
		if (!approval || !state.team) return;
		var rowEl = approvalRows(approval)[APPROVAL_DRAFT.quote];
		var quoteObj = rowEl
			? tr('teams.ap.title') +
				' · ' +
				tr(rowEl[0]) +
				': ' +
				String(rowEl[1]).replace(/\s+/g, ' ').slice(0, 280)
			: tr('teams.ap.title') + ': ' + (approval.title || '');
		var quotes = quoteModule();
		var whoVal = String(approval.requested_by || '');
		var memberItem =
			whoVal && whoVal.indexOf('mandate:') !== 0 ? findMember(state.team.members, whoVal) : null;
		var bodyEl = {
			text: quotes ? quotes.ghep(quoteObj, wordList) : quoteObj + '\n\n' + wordList,
			mentions:
				memberItem && (!memberItem.status || memberItem.status === 'active') ? [whoVal] : [],
			as_job: false,
			client_msg_id: APPROVAL_DRAFT.cid || (APPROVAL_DRAFT.cid = newClientId()),
			// answering the card clears its bell notice on the server
			approval_id: data.ap,
		};
		var teamAtStart = state.activeId;
		button.disabled = true;
		return request('POST', teamPath('/messages'), bodyEl)
			.then(function (resp) {
				button.disabled = false;
				if (state.activeId !== teamAtStart) return;
				if (resp.code !== 200) {
					showError(resp);
					return;
				}
				APPROVAL_DRAFT.id = '';
				APPROVAL_DRAFT.draft = '';
				APPROVAL_DRAFT.quote = -1;
				APPROVAL_DRAFT.mode = 'ask';
				APPROVAL_DRAFT.cid = '';
				fetchMessages(false).then(function () {
					renderMessages(true);
				});
				fetchQueue();
			})
			.catch(function () {
				button.disabled = false;
				showNote(tr('teams.err_network'));
			}); // a retry reuses the client id
	}

	// ---- job reply box (browser part) ----

	function jobReplyBox() {
		return JOB_REPLY_DRAFT.id && state.el
			? state.el.querySelector('.tm-jr-rp[data-jr-rp="' + JOB_REPLY_DRAFT.id + '"]')
			: null;
	}
	function keepJobReplyDraft() {
		var areaEl = jobReplyBox() && jobReplyBox().querySelector('.tm-jr-ta');
		if (areaEl) JOB_REPLY_DRAFT.draft = areaEl.value;
	}
	function restoreJobReplyDraft(focusEl) {
		var areaEl = jobReplyBox() && jobReplyBox().querySelector('.tm-jr-ta');
		if (!areaEl) return;
		if (!areaEl.value && JOB_REPLY_DRAFT.draft) areaEl.value = JOB_REPLY_DRAFT.draft;
		if (
			focusEl &&
			!(
				typeof matchMedia === 'function' &&
				matchMedia('(pointer: coarse)').matches &&
				!areaEl.value
			)
		) {
			try {
				areaEl.focus();
				areaEl.setSelectionRange(areaEl.value.length, areaEl.value.length);
			} catch (ev) {}
		}
	}

	// Opens the reply box of job `ident`; the same id or "" closes it. From the composer pill, the Jobs tab
	// opens with the box ready.
	function jobReplyOpen(ident, button) {
		var viaStrip = !!(button && button.closest && button.closest('.tm-jobs'));
		var nextVal = ident && (viaStrip || ident !== JOB_REPLY_DRAFT.id) ? ident : '';
		if (nextVal !== JOB_REPLY_DRAFT.id) {
			JOB_REPLY_DRAFT.draft = '';
			JOB_REPLY_DRAFT.cid = '';
			JOB_REPLY_DRAFT.mode = 'answer';
		} else keepJobReplyDraft();
		JOB_REPLY_DRAFT.id = nextVal;
		if (nextVal && !(state.side && state.tab === 'jobs')) showSidePanel('jobs', button);
		else renderSide(true);
		restoreJobReplyDraft(!!nextVal);
	}

	function blockedTask(ident) {
		return (
			((state.queue && state.queue.blocked) || []).filter(function (it) {
				return it.id === ident;
			})[0] || null
		);
	}

	function sendJobReply(button, data) {
		var areaEl = jobReplyBox() && jobReplyBox().querySelector('.tm-jr-ta');
		var wordList = areaEl ? areaEl.value.trim() : '';
		if (!wordList) {
			if (areaEl) areaEl.focus();
			showNote(tr('teams.ap.need_words'));
			return;
		}
		var jobItem = blockedTask(data.jrTask);
		if (!jobItem || !state.team) return;
		var part = jobReplyPayload(
			jobItem,
			data.jrSend,
			wordList,
			state.team.members,
			JOB_REPLY_DRAFT.cid || (JOB_REPLY_DRAFT.cid = newClientId()),
		);
		var teamAtStart = state.activeId;
		button.disabled = true;
		return request('POST', teamPath(part.path), part.body)
			.then(function (resp) {
				button.disabled = false;
				if (state.activeId !== teamAtStart) return;
				if (resp.code !== 200) {
					showError(resp);
					return;
				}
				JOB_REPLY_DRAFT.id = '';
				JOB_REPLY_DRAFT.draft = '';
				JOB_REPLY_DRAFT.cid = '';
				JOB_REPLY_DRAFT.mode = 'answer';
				showNote(tr(part.mode === 'ask' ? 'teams.jr.asked' : 'teams.jr.answered'));
				renderSide(true);
				fetchMessages(false).then(function () {
					renderMessages(true);
				});
				fetchQueue();
			})
			.catch(function () {
				button.disabled = false;
				showNote(tr('teams.err_network'));
			}); // a retry reuses the client id
	}

	function sendFn() {
		var inputEl = state.el.querySelector('.tm-input');
		if (!inputEl || !state.team) return;
		// While recording: stop, wait for the final words, then send them.
		if (state.dict && state.dictState !== 'idle') {
			state.dictSend = true;
			if (state.dict.active()) state.dict.stop();
			return;
		}
		var typedText = inputEl.value.trim();
		if (
			state.atts.some(function (item) {
				return item.busy;
			})
		) {
			showNote(tr('teams.attach_wait'));
			return;
		}
		// Failed uploads are never dropped silently: remove or resend them first.
		if (
			state.atts.some(function (item) {
				return item.err;
			})
		) {
			showNote(tr('app.att_failed_send'));
			return;
		}
		var attachments = state.atts.filter(function (item) {
			return item.path && !item.err;
		});
		if (!typedText && !attachments.length) return;
		endMic();
		clearNextSuggestion();
		var scanVal = mentionScan(typedText, state.team.members, state.picked);
		if (scanVal.ambiguous.length) {
			renderHint();
			return;
		}
		var mentionList = scanVal.keys;
		// A reply puts the quoted message on top as a markdown quote, readable by every engine, and calls the
		// replied-to assistant when nobody is mentioned.
		var quotes = quoteModule();
		// A /skill call leads as the skill block, followed by the quote and the words.
		var SLASH = window.NaotaSlash;
		var skillUse =
			SLASH && SLASH.buildSkillInvocation
				? skillCall(
						typedText,
						(state.skills || []).map(function (key) {
							return key.slug;
						}),
					)
				: null;
		var wordList = skillUse ? skillUse.rest : typedText;
		var textVal = state.replyTo && quotes ? quotes.ghep(state.replyTo.quote, wordList) : wordList;
		if (skillUse) textVal = SLASH.buildSkillInvocation(skillUse.cmd, textVal, skillUse.mid);
		if (state.replyTo && state.replyTo.key && !mentionList.length)
			mentionList = [state.replyTo.key];
		// Shows immediately as a pending bubble keyed by its client id until the server copy arrives. Retries reuse
		// the id so the server returns the stored message instead of adding a turn.
		var outboxEntry = {
			cid: newClientId(),
			text: textVal,
			typed: typedText,
			atts: attachments,
			replyTo: state.replyTo,
			asJob: state.asJob,
			picked: state.picked,
			ts: Date.now() / 1000,
			state: 'sending',
			err: '',
		};
		var bodyEl = {
			text: textVal,
			mentions: mentionList,
			as_job: state.asJob,
			client_msg_id: outboxEntry.cid,
		};
		if (scanVal.all) bodyEl.mention_all = true;
		if (attachments.length)
			bodyEl.attachments = attachments.map(function (item) {
				return { path: item.path, name: item.name, kind: item.kind };
			});
		outboxEntry.body = bodyEl;
		// Sending while filtered to one job: the message belongs to the full chat, so return to it.
		if (state.filterTask) {
			state.filterTask = '';
			state.taskDetail = null;
			renderFilterbar();
		}
		state.outbox.push(outboxEntry);
		// The composer is free again immediately.
		state.pending = null;
		state.asJob = false;
		state.picked = [];
		state.replyTo = null;
		state.plusOpen = false;
		inputEl.value = '';
		state.atts = [];
		renderComposer();
		var retryAgain = state.el.querySelector('.tm-input');
		if (retryAgain) retryAgain.focus();
		renderMessages(true);
		sendOutboxEntry(outboxEntry);
	}

	// POSTs one outbox message. 200: kept as sent until the server copy appears. 4xx with an empty composer:
	// the draft returns to the composer with the error. Network error, timeout or 5xx: the bubble shows "Not
	// sent" with Retry.
	function sendOutboxEntry(outboxEntry) {
		var teamAtStart = state.activeId;
		outboxEntry.state = 'sending';
		outboxEntry.err = '';
		var hasFailed = function (whyVal) {
			if (state.activeId !== teamAtStart || state.outbox.indexOf(outboxEntry) < 0) return;
			outboxEntry.state = 'failed';
			outboxEntry.err = whyVal;
			renderMessages(false);
		};
		request('POST', teamPath('/messages'), outboxEntry.body)
			.then(function (resp) {
				if (state.activeId !== teamAtStart || state.outbox.indexOf(outboxEntry) < 0) return;
				if (resp.code === 200) {
					outboxEntry.state = 'sent';
					outboxEntry.mid = resp.j.message_id;
					if (outboxEntry.atts.length && state.side && state.tab === 'info') fetchInfo();
					showNote(
						resp.j.notes && resp.j.notes.length
							? resp.j.notes
									.filter(function (cnt) {
										return !/^[a-z_]+$/.test(cnt);
									})
									.join(' · ')
							: '',
					);
					if ((resp.j.notes || []).indexOf('daily_cap') >= 0) showNote(tr('teams.daily_cap'));
					// The bubble goes only after the server copy is on screen; a failed or late load no longer removes the
					// message.
					fetchMessages(false).then(function () {
						trimOutbox();
						renderMessages(false);
					});
					fetchQueue();
					return;
				}
				var field = state.el.querySelector('.tm-input');
				if (
					resp.code >= 400 &&
					resp.code < 500 &&
					field &&
					!field.value.trim() &&
					!state.atts.length &&
					!state.replyTo
				) {
					discardEntry(outboxEntry, false);
					field.value = outboxEntry.typed;
					state.atts = outboxEntry.atts;
					state.replyTo = outboxEntry.replyTo;
					state.asJob = outboxEntry.asJob;
					state.picked = outboxEntry.picked;
					renderComposer();
					renderMessages(false);
					showError(resp);
					renderHint();
					return;
				}
				hasFailed(tr('teams.err', { e: (resp.j && resp.j.error) || resp.code || '?' }));
			})
			.catch(function () {
				hasFailed(tr('teams.err_network'));
			});
	}

	// Removes a message from the outbox; `isDone` means delivered, so picture previews are released.
	function discardEntry(outboxEntry, isDone) {
		var idx = state.outbox.indexOf(outboxEntry);
		if (idx >= 0) state.outbox.splice(idx, 1);
		if (isDone) clearAttachments(outboxEntry.atts);
	}

	// Delivered messages whose server copy is in the list leave the outbox and free their previews.
	function trimOutbox() {
		var haveSet = {},
			idList = {};
		state.msgs.forEach(function (msg) {
			if (msg.client_msg_id) haveSet[msg.client_msg_id] = true;
			idList[Number(msg.id)] = true;
		});
		state.outbox.slice().forEach(function (part) {
			if (part.state === 'sent' && (haveSet[part.cid] || (part.mid && idList[Number(part.mid)])))
				discardEntry(part, true);
		});
	}

	// Outbox messages not yet replaced by the server copy (which may arrive by socket before the POST answers).
	function pendingRows() {
		var haveSet = {},
			idList = {};
		state.msgs.forEach(function (msg) {
			if (msg.client_msg_id) haveSet[msg.client_msg_id] = true;
			idList[Number(msg.id)] = true;
		});
		return state.outbox.filter(function (part) {
			return !haveSet[part.cid] && !(part.mid && idList[Number(part.mid)]);
		});
	}

	// Pending owner message: same bubble as sent, with "Sending..." or "Not sent" plus Retry and Remove.
	function pendingHtml(part) {
		var hasFailed = part.state === 'failed';
		var fakeEl = { id: '', ts: part.ts, author_kind: 'owner', content: part.text, meta: {} };
		var fileList = (part.atts || [])
			.map(function (item) {
				return (
					'<span class="tm-file' +
					(item.url ? ' is-img' : '') +
					'">' +
					(item.url ? '<img src="' + escapeHtml(item.url) + '" alt="">' : iconSvg('file-text')) +
					'<span>' +
					escapeHtml(item.name) +
					'</span></span>'
				);
			})
			.join('');
		var stateObj = hasFailed
			? // short label; the reason sits in the tooltip
				iconSvg('triangle-alert') +
				'<span class="tm-pending-why" title="' +
				escapeHtml(part.err || '') +
				'">' +
				escapeHtml(tr('teams.send_failed')) +
				'</span>' +
				'<button type="button" class="ws-btn tm-pending-retry" data-out-retry="' +
				escapeHtml(part.cid) +
				'">' +
				escapeHtml(tr('teams.retry_action')) +
				'</button><button type="button" class="tm-bar-x" data-out-drop="' +
				escapeHtml(part.cid) +
				'" aria-label="' +
				escapeHtml(tr('teams.send_remove')) +
				'" title="' +
				escapeHtml(tr('teams.send_remove')) +
				'">' +
				iconSvg('x') +
				'</button>'
			: // delivered but the server copy is not shown yet; never "Sending..." forever
				'<span>' +
				escapeHtml(tr(part.state === 'sent' ? 'teams.sent_ok' : 'app.sending')) +
				'</span>';
		return (
			'<div class="tm-msg tm-msg-owner tm-msg-pending' +
			(hasFailed ? ' is-failed' : '') +
			'" data-cid="' +
			escapeHtml(part.cid) +
			'">' +
			'<div class="tm-col"><div class="tm-bubble">' +
			bodyHtml(fakeEl, true) +
			(fileList ? '<div class="tm-files">' + fileList + '</div>' : '') +
			'</div><div class="tm-pending-st" role="status">' +
			stateObj +
			'</div></div></div>'
		);
	}

	// An "@" right after a letter or digit is an email address: no suggestions, no mention.
	function emailBefore(beforeVal) {
		var msg = String(beforeVal || '').match(/(^|[\s\S])@[^\s@]*$/);
		if (!msg) return false;
		return !!msg[1] && /[\p{L}\p{N}_.+-]/u.test(msg[1]);
	}

	function suggestionQuery(inputEl) {
		var beforeVal = inputEl.value.slice(0, inputEl.selectionStart || 0);
		var msg = beforeVal.match(/@([^\s@]*)$/);
		if (!msg || emailBefore(beforeVal)) return null;
		return msg[1];
	}

	// "/" lists the brain's skills in the @ suggestion box. Session commands like /new or /model act on private
	// chats and are not offered.
	function fetchSkills() {
		var other = currentBrain();
		if (state.skills && state.skillsBrain === other) return Promise.resolve(state.skills);
		return fetch('/skills?brain=' + qv(other), { credentials: 'same-origin' })
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.catch(function () {
				return {};
			})
			.then(function (data) {
				state.skills = (data && data.skills) || [];
				state.skillsBrain = other;
				return state.skills;
			});
	}
	function suggestSkills(inputEl, boxEl, token) {
		if (!state.skills || state.skillsBrain !== currentBrain()) {
			hideSuggestions();
			fetchSkills().then(function () {
				if (state && state.el && state.el.isConnected && state.skills) suggestFn();
			});
			return;
		}
		var EXTRA = window.NaotaSlash;
		var itemList = state.skills
			.filter(function (key) {
				return key && key.slug;
			})
			.map(function (key) {
				return {
					kind: 'skill',
					cmd: key.slug,
					name: key.name || key.slug,
					group: key.group || '',
					desc: key.description || '',
				};
			});
		var listEl = (
			EXTRA && EXTRA.filterItems ? EXTRA.filterItems(itemList, token.query) : itemList
		).slice(0, 8);
		state.sugKeys = listEl.map(function (key) {
			return '/' + key.cmd;
		});
		if (state.sugIdx == null || state.sugIdx >= listEl.length) state.sugIdx = 0;
		boxEl.hidden = !listEl.length;
		inputEl.setAttribute('aria-expanded', listEl.length ? 'true' : 'false');
		boxEl.innerHTML = listEl
			.map(function (key, idx) {
				var isOn = idx === state.sugIdx;
				return (
					'<button type="button" class="tm-sug-item tm-sug-skill' +
					(isOn ? ' is-active' : '') +
					'" role="option" id="tm-sug-' +
					idx +
					'" aria-selected="' +
					(isOn ? 'true' : 'false') +
					'" data-skill="' +
					escapeHtml(key.cmd) +
					'">' +
					'<span class="tm-sug-all" aria-hidden="true">' +
					iconSvg('sparkles') +
					'</span>' +
					'<span class="tm-sug-text"><span class="tm-sug-name">/' +
					escapeHtml(key.cmd) +
					(key.name !== key.cmd
						? ' <span class="tm-sug-slug">' + escapeHtml(key.name) + '</span>'
						: '') +
					'</span>' +
					(key.desc ? '<span class="tm-sug-role">' + escapeHtml(key.desc) + '</span>' : '') +
					'</span></button>'
				);
			})
			.join('');
		if (listEl.length) inputEl.setAttribute('aria-activedescendant', 'tm-sug-' + state.sugIdx);
		else inputEl.removeAttribute('aria-activedescendant');
	}
	function chooseSkill(slugVal) {
		var inputEl = state.el.querySelector('.tm-input');
		if (!inputEl || !slugVal) return;
		var position = inputEl.selectionStart || inputEl.value.length;
		var beforeVal = inputEl.value
			.slice(0, position)
			.replace(/\/([\p{L}\p{M}0-9_-]*)$/u, '/' + slugVal + ' ');
		inputEl.value = beforeVal + inputEl.value.slice(position);
		try {
			inputEl.setSelectionRange(beforeVal.length, beforeVal.length);
		} catch (ev) {}
		inputEl.focus();
		autoGrow(inputEl);
		state.pending = null;
		hideSuggestions();
		renderHint();
	}

	function suggestFn() {
		var inputEl = state.el.querySelector('.tm-input');
		var boxEl = state.el.querySelector('.tm-sug');
		if (!inputEl || !boxEl || !state.team) return;
		var EXTRA = window.NaotaSlash;
		var token =
			EXTRA && EXTRA.tokenAtCaret
				? EXTRA.tokenAtCaret(inputEl.value, inputEl.selectionStart || 0)
				: null;
		if (token) return suggestSkills(inputEl, boxEl, token);
		var queryText = suggestionQuery(inputEl);
		if (queryText === null) {
			hideSuggestions();
			return;
		}
		var listEl = mentionMatches(
			state.team.members,
			queryText,
			mentionsFromText(inputEl.value, state.team.members, state.picked),
		);
		var seenMap = {};
		(state.team.members || []).forEach(function (item) {
			if (item.status && item.status !== 'active') return;
			var cnt = foldName(item.name || item.slug).trim();
			seenMap[cnt] = (seenMap[cnt] || 0) + 1;
		});
		var activeCount = (state.team.members || []).filter(function (item) {
			return !item.status || item.status === 'active';
		}).length;
		var withEveryone = activeCount > 1 && EVERYONE_TOKEN.indexOf(foldName(queryText).trim()) === 0;
		if (withEveryone)
			listEl = [
				{
					agent_key: '*all',
					name: '@' + EVERYONE_TOKEN,
					title: tr('teams.mention_all', { n: activeCount }),
					all: true,
				},
			].concat(listEl);
		state.sugKeys = listEl.map(function (item) {
			return item.agent_key;
		});
		if (state.sugIdx == null || state.sugIdx >= listEl.length) state.sugIdx = 0;
		boxEl.hidden = !listEl.length;
		inputEl.setAttribute('aria-expanded', listEl.length ? 'true' : 'false');
		boxEl.innerHTML = listEl
			.map(function (item, idx) {
				// Duplicate names get the short slug to tell them apart; the assistant role sits under the name.
				var isDuplicate = !item.all && seenMap[foldName(item.name || item.slug).trim()] > 1;
				var isOn = idx === state.sugIdx;
				return (
					'<button type="button" class="tm-sug-item' +
					(isOn ? ' is-active' : '') +
					'" role="option" id="tm-sug-' +
					idx +
					'" aria-selected="' +
					(isOn ? 'true' : 'false') +
					'" data-mention="' +
					escapeHtml(item.agent_key) +
					'">' +
					(item.all
						? '<span class="tm-sug-all" aria-hidden="true">' + iconSvg('users') + '</span>'
						: agentAvatarMarkup(item, 28)) +
					'<span class="tm-sug-text"><span class="tm-sug-name">' +
					escapeHtml(item.name || item.slug) +
					(isDuplicate ? ' <span class="tm-sug-slug">' + escapeHtml(item.slug) + '</span>' : '') +
					'</span>' +
					(item.title ? '<span class="tm-sug-role">' + escapeHtml(item.title) + '</span>' : '') +
					'</span></button>'
				);
			})
			.join('');
		if (listEl.length) inputEl.setAttribute('aria-activedescendant', 'tm-sug-' + state.sugIdx);
		else inputEl.removeAttribute('aria-activedescendant');
	}

	function hideSuggestions() {
		var boxEl = state.el.querySelector('.tm-sug');
		if (boxEl) boxEl.hidden = true;
		state.sugKeys = [];
		state.sugIdx = 0;
		var inputEl = state.el.querySelector('.tm-input');
		if (inputEl) {
			inputEl.setAttribute('aria-expanded', 'false');
			inputEl.removeAttribute('aria-activedescendant');
		}
	}

	// Keys while suggestions are open: up/down move, Enter or Tab insert, Escape closes. Returns true when
	// handled. IME composition is left alone.
	function handleSuggestKey(ev) {
		var boxEl = state.el.querySelector('.tm-sug');
		if (
			!boxEl ||
			boxEl.hidden ||
			!(state.sugKeys || []).length ||
			ev.isComposing ||
			ev.keyCode === 229
		)
			return false;
		var cnt = state.sugKeys.length;
		if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
			ev.preventDefault();
			state.sugIdx = ((state.sugIdx || 0) + (ev.key === 'ArrowDown' ? 1 : cnt - 1)) % cnt;
			suggestFn();
			return true;
		}
		if ((ev.key === 'Enter' && !ev.shiftKey) || ev.key === 'Tab') {
			ev.preventDefault();
			chooseMention(state.sugKeys[state.sugIdx || 0]);
			return true;
		}
		if (ev.key === 'Escape') {
			ev.preventDefault();
			hideSuggestions();
			return true;
		}
		return false;
	}

	function chooseMention(keyName) {
		if (String(keyName || '').charAt(0) === '/') return chooseSkill(String(keyName).slice(1));
		var inputEl = state.el.querySelector('.tm-input');
		if (inputEl && keyName === '*all') {
			// @all is read straight from the text (mentionScan), no pick needed.
			var atPos = inputEl.selectionStart || inputEl.value.length;
			var uptoVal = inputEl.value
				.slice(0, atPos)
				.replace(/@([^\s@]*)$/, '@' + EVERYONE_TOKEN + ' ');
			inputEl.value = uptoVal + inputEl.value.slice(atPos);
			try {
				inputEl.setSelectionRange(uptoVal.length, uptoVal.length);
			} catch (ev) {}
			inputEl.focus();
			autoGrow(inputEl);
			keyName = '';
		}
		if (inputEl && keyName) {
			var labelText = displayName(state.team.members, keyName);
			var position = inputEl.selectionStart || inputEl.value.length;
			var beforeVal = inputEl.value
				.slice(0, position)
				.replace(/@([^\s@]*)$/, '@' + labelText + ' ');
			inputEl.value = beforeVal + inputEl.value.slice(position);
			try {
				inputEl.setSelectionRange(beforeVal.length, beforeVal.length);
			} catch (ev) {}
			inputEl.focus();
			autoGrow(inputEl);
			// Store the chosen key with the token text: same-name members stay distinct and editing the token cancels.
			// Picks whose token vanished are dropped so they cannot claim a new token.
			var lowered = (
				inputEl.value.normalize ? inputEl.value.normalize('NFC') : inputEl.value
			).toLowerCase();
			state.picked = (state.picked || [])
				.filter(function (part) {
					if (!part || typeof part !== 'object') return true;
					var ln = String(part.label || '');
					return (
						lowered.indexOf('@' + (ln.normalize ? ln.normalize('NFC') : ln).toLowerCase()) >= 0
					);
				})
				.concat([{ key: keyName, label: labelText }]);
		}
		state.pending = null;
		hideSuggestions();
		renderHint();
	}

	function dropMention(keyName) {
		var inputEl = state.el.querySelector('.tm-input');
		if (!inputEl || !state.team) return;
		if (keyName === '*all') {
			inputEl.value = inputEl.value.replace(
				new RegExp('(^|\\s)@' + EVERYONE_TOKEN + '(?![\\p{L}\\p{M}\\p{N}_])\\s?', 'giu'),
				'$1',
			);
			state.pending = null;
			autoGrow(inputEl);
			inputEl.focus();
			renderHint();
			return;
		}
		var resp = removeMention(inputEl.value, state.team.members, state.picked, keyName);
		inputEl.value = resp.text;
		state.picked = resp.picked;
		state.pending = null;
		autoGrow(inputEl);
		inputEl.focus();
		renderHint();
	}

	function applyResult(resp, afterVal) {
		if (resp.code === 409 && resp.j && resp.j.queue) {
			state.queue = resp.j.queue;
			lessonTitles(state.queue);
			showNote(tr('teams.queue_changed'));
			renderJobs();
			renderSide();
			return;
		}
		if (resp.code !== 200) return showError(resp);
		if (resp.j && resp.j.team) state.team = resp.j.team;
		if (resp.j && resp.j.queue) state.queue = resp.j.queue;
		if (afterVal) afterVal();
		fetchQueue();
		fetchTeam();
		fetchTeams(false);
	}

	function applyLevel(cnt, inputEl) {
		if (!state.team) return;
		var wasVal = levelOf(state.team);
		if (cnt === 3 && typeof confirm === 'function' && !confirm(tr('teams.level_3_confirm'))) {
			if (inputEl) inputEl.checked = false;
			renderSide();
			return;
		}
		var bodyEl =
			cnt === 1
				? { mode: 'limited', reason: 'owner_level_1' }
				: { mode: 'full', grant: grantFor(cnt) };
		if (cnt === 1 && wasVal === 1) return;
		request('POST', teamPath('/authority'), bodyEl).then(function (resp) {
			// On error redraw so the selection reflects the level actually applied.
			if (resp.code !== 200) {
				showError(resp);
				renderSide(true);
				return;
			}
			showNote(tr('teams.saved'));
			applyResult(resp, renderSide);
		});
	}

	// Pin / Unpin row menu (long press or right click). Escape (focus back to the row), outside click or a
	// choice closes it.
	function showRowMenu(ident) {
		state.rowMenu = ident;
		state.tagMenu = null;
		state.focusRowMenu = true;
		renderList();
	}

	function hideRowMenu(focusListRow) {
		var ident = state.rowMenu;
		state.rowMenu = null;
		state.tagMenu = null;
		renderList();
		if (focusListRow && ident) {
			var rowEl = state.el.querySelector('.tm-team[data-team="' + ident + '"]');
			if (rowEl) rowEl.focus();
		}
	}

	// Pin from the list, saved like the switch in the Team tab. Dependencies are injected for tests: postFn(on)
	// sends, notify(text, retry) reports, reload() refreshes on success. HTTP or network errors show a visible
	// note with Retry.
	function pinTeamWith(ident, isOn, button, dependsOn) {
		var boxEl = { checked: isOn, disabled: false };
		if (button) button.disabled = true;
		var retryAgain = function () {
			return pinTeamWith(ident, isOn, null, dependsOn);
		};
		return savePin(
			boxEl,
			function (wanted) {
				return dependsOn.post(wanted);
			},
			function () {
				if (button) button.disabled = false;
				dependsOn.reload();
			},
			function (resp) {
				if (button) button.disabled = false;
				dependsOn.notify(
					resp && resp.network
						? tr('teams.err_network')
						: tr('teams.err', {
								e: (resp && resp.j && resp.j.error) || (resp && resp.code) || '?',
							}),
					retryAgain,
				);
			},
		);
	}

	function togglePinTeam(ident, isOn, button) {
		return pinTeamWith(ident, isOn, button, {
			post: function (wanted) {
				return request('POST', '/teams/' + qv(ident) + '/pin', { on: wanted });
			},
			notify: showNote,
			reload: function () {
				fetchTeams(false);
				if (ident === state.activeId) fetchTeam();
			},
		});
	}

	// Download the team bundle. Chat history, keys, model choices and Auto switches are never included.
	function exportTeam(ident) {
		var item = document.createElement('a');
		item.href = '/teams/' + qv(ident) + '/export?brain=' + qv(currentBrain());
		item.rel = 'noopener';
		document.body.appendChild(item);
		item.click();
		item.remove();
		showNote(tr('teams.share_note'));
	}

	// Import a team bundle: preview who joins and how many skills, then one confirmation.
	function importTeamFile() {
		// Same in-page picker as attachments so iOS keeps it alive.
		pickFiles(function (fileList) {
			var fileObj = fileList[0];
			if (!fileObj) return;
			var sendFn = function (previewText0) {
				var formData = new FormData();
				formData.append('file', fileObj);
				formData.append('brain', currentBrain());
				formData.append('preview', previewText0 ? '1' : '0');
				return fetch('/teams/import', {
					method: 'POST',
					credentials: 'same-origin',
					body: formData,
				}).then(function (resp) {
					return resp.json().catch(function () {
						return {};
					});
				});
			};
			sendFn(true).then(function (pvVal) {
				if (!pvVal || !pvVal.ok) {
					showNote((pvVal && pvVal.error) || tr('teams.import_bad'));
					return;
				}
				var askItem = tr('teams.import_confirm', {
					name: pvVal.name,
					n: (pvVal.members || []).length,
					s: (pvVal.skills || []).length,
				});
				if (typeof confirm === 'function' && !confirm(askItem)) return;
				sendFn(false).then(function (resp) {
					if (!resp || !resp.ok) {
						showNote((resp && resp.error) || tr('teams.import_bad'));
						return;
					}
					showNote(
						tr('teams.imported', {
							name: (resp.team && resp.team.name) || pvVal.name,
							kept: (resp.kept || []).length,
						}),
					);
					fetchTeams(false);
				});
			});
		}, '.zip,application/zip');
	}

	function toggleMute(ident, isOn, button) {
		return pinTeamWith(ident, isOn, button, {
			post: function (wanted) {
				return request('POST', '/teams/' + qv(ident) + '/mute', { on: wanted });
			},
			notify: showNote,
			reload: function () {
				fetchTeams(false);
			},
		});
	}

	// ---- member picker (team-picker.js) ----

	function tagPickerApi() {
		return (typeof window !== 'undefined' && window.NaotaTeamPicker) || null;
	}

	// Assistants from the Partners page (name, role, tags, picture), the same source as its left column.
	function fetchRoster() {
		if (state.pickSt) state.pickSt.rosterState = 'loading';
		return request('GET', '/agents?prompt=0').then(
			function (resp) {
				if (resp.code === 200) state.roster = resp.j.agents || [];
				if (state.pickSt) state.pickSt.rosterState = resp.code === 200 ? 'ok' : 'error';
			},
			function () {
				if (state.pickSt) state.pickSt.rosterState = 'error';
			},
		);
	}

	function showPicker(modeVal, openerEl) {
		if (!tagPickerApi()) return;
		var excluded =
			modeVal === 'add' && state.team
				? (state.team.members || [])
						.filter(function (msg) {
							return !msg.status || msg.status === 'active';
						})
						.map(function (msg) {
							return msg.slug;
						})
				: [];
		// `reqId` is unique per open of the create box, so a double click or a resend returns the team already
		// created.
		state.pickSt = {
			mode: modeVal,
			query: '',
			tag: '',
			selected: [],
			leader: '',
			leaderTouched: false,
			leaderDropped: false,
			name: '',
			desc: '',
			descOpen: false,
			exclude: excluded,
			saving: false,
			error: '',
			rosterState: (state.roster || []).length ? 'ok' : 'loading',
			// documents picked in the create box (docs, links, brain file search)
			docs: [],
			links: [],
			docQuery: '',
			docResults: [],
			docState: 'idle',
			docsOpen: false,
			linkDraft: '',
			linkBad: false,
			// GitHub repos picked in the create box, attached to the team chat once created
			repos: [],
			repoOpen: false,
			reqId: newClientId(),
		};
		state.pickOpener = openerEl || null;
		document.removeEventListener('keydown', onPickerEscape, true);
		document.addEventListener('keydown', onPickerEscape, true);
		renderPicker('all');
		fetchRoster().then(function () {
			if (state.pickSt) renderPicker('all');
		});
	}

	// Escape closes the picker even if focus left the overlay.
	function onPickerEscape(ev) {
		if (ev.key === 'Escape' && state && state.pickSt) {
			ev.preventDefault();
			hidePicker();
		}
	}

	function hidePicker() {
		document.removeEventListener('keydown', onPickerEscape, true);
		state.pickSt = null;
		if (state.pickHost) {
			state.pickHost.remove();
			state.pickHost = null;
		}
		var goBack = state.pickOpener;
		state.pickOpener = null;
		if (goBack && goBack.isConnected) {
			try {
				goBack.focus();
			} catch (ev) {}
		}
	}

	// Redraw only what changed: search or tag change replaces the list (caret kept); a pick replaces chips,
	// list, coordinator field and footer; "all" rebuilds everything.
	function renderPicker(piece) {
		var PICK = tagPickerApi();
		var stateObj = state.pickSt;
		if (!PICK || !stateObj) return;
		// The overlay attaches to <body>: the page sits in .cview, a lower stacking context, so the app bar would
		// cover the close button on phones. Events bind on the overlay directly.
		var hostEl = state.pickHost;
		if (!hostEl || !hostEl.isConnected) {
			hostEl = document.createElement('div');
			hostEl.className = 'tmp-host';
			document.body.appendChild(hostEl);
			hostEl.addEventListener('click', handleClick);
			hostEl.addEventListener('change', handleChange);
			hostEl.addEventListener('input', handleInput);
			hostEl.addEventListener('keydown', handleKey);
			state.pickHost = hostEl;
		}
		var rosterList = state.roster || [];
		if (piece === 'all' || !hostEl.firstChild) {
			hostEl.innerHTML = PICK.html(stateObj, rosterList);
			var firstEl = hostEl.querySelector(
				stateObj.mode === 'create' ? '.tmp-name-input' : '.tmp-search-input',
			);
			if (firstEl && !(typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches))
				firstEl.focus();
			pickerMountRepos(); // the repo picker is live DOM lost by a full redraw, so remount it
			return;
		}
		var putFn = function (selector, markup) {
			var boxEl = hostEl.querySelector(selector);
			if (boxEl) boxEl.innerHTML = markup;
		};
		putFn('.tmp-tags-box', PICK.tagsHtml(rosterList, stateObj));
		putFn('.tmp-list', PICK.listHtml(rosterList, stateObj));
		if (piece === 'filter') return;
		putFn('.tmp-selected-box', PICK.selectedHtml(rosterList, stateObj));
		putFn('.tmp-preview-box', PICK.previewHtml(rosterList, stateObj));
		putFn('.tmp-foot-box', PICK.footerHtml(stateObj));
		var errObj = hostEl.querySelector('.tmp-error');
		if (errObj && !stateObj.error) errObj.remove();
	}

	function pickerToggle(slugVal) {
		var wasVal = document.activeElement;
		var viaChip = wasVal && wasVal.classList && wasVal.classList.contains('tmp-sel-x');
		state.pickSt = tagPickerApi().toggle(state.pickSt, slugVal);
		state.pickSt.error = '';
		renderPicker('pick');
		// A redraw replaced the focused node: refocus the same control (or the search after a chip x) so the
		// keyboard flow and Escape keep working.
		var hostEl = state.pickHost;
		var goBack =
			hostEl &&
			(viaChip
				? hostEl.querySelector('.tmp-search-input')
				: hostEl.querySelector(
						'.tmp-check[data-pick-slug="' +
							(window.CSS && CSS.escape ? CSS.escape(slugVal) : slugVal) +
							'"]',
					));
		// preventScroll: the row is already visible, do not let focus scroll the picker.
		if (goBack) {
			try {
				goBack.focus({ preventScroll: true });
			} catch (ev) {}
		}
	}

	function pickerFail(msgText) {
		if (!state.pickSt) return;
		state.pickSt.saving = false;
		state.pickSt.error = msgText;
		renderPicker('all');
	}

	// ---- documents in the create box ---- Nothing is attached while the box is open; picks live in
	// state.pickSt and go with POST /teams. Only changed parts redraw so the inputs keep their caret.
	function renderDocPicker(wholeText) {
		var PICK = tagPickerApi(),
			stateObj = state.pickSt,
			hostEl = state.pickHost;
		if (!PICK || !stateObj || !hostEl) return;
		var putFn = function (selector, markup) {
			var boxEl = hostEl.querySelector(selector);
			if (boxEl) boxEl.innerHTML = markup;
		};
		if (wholeText) {
			putFn('.tmp-docs-box', PICK.docsHtml(stateObj));
			pickerMountRepos();
		} else {
			putFn('.tmp-docs-chips', PICK.docChipsHtml(stateObj));
			putFn('.tmp-doc-results', PICK.docResultsHtml(stateObj));
			putFn('.tmp-docs-sum', PICK.docsSummaryHtml(stateObj));
		}
		putFn('.tmp-foot-box', PICK.footerHtml(stateObj));
	}

	// GitHub repos in the create box, same picker as the Info tab, but ticks only change state.pickSt.repos;
	// submitPickerForm attaches them to the new team. Remounted after each full redraw of the documents block.
	function pickerToggleRepos() {
		var stateObj = state.pickSt;
		if (!stateObj) return;
		stateObj.repoOpen = !stateObj.repoOpen;
		var hostEl = state.pickHost,
			boxEl = hostEl && hostEl.querySelector('.tmp-repo-box'),
			button = hostEl && hostEl.querySelector('.tmp-repo-open');
		if (button) button.setAttribute('aria-expanded', stateObj.repoOpen ? 'true' : 'false');
		if (boxEl) {
			boxEl.hidden = !stateObj.repoOpen;
			if (!stateObj.repoOpen) boxEl.innerHTML = '';
		}
		pickerMountRepos();
	}
	function pickerMountRepos() {
		var stateObj = state.pickSt,
			hostEl = state.pickHost,
			GITHUB = window.NaotaTeamGithub;
		var boxEl = hostEl && hostEl.querySelector('.tmp-repo-box');
		if (!stateObj || !stateObj.repoOpen || !boxEl || !GITHUB || stateObj.mode !== 'create') return;
		boxEl.hidden = false;
		GITHUB.panel(boxEl, {
			brain: currentBrain,
			current: function () {
				return (state.pickSt && state.pickSt.repos) || [];
			},
			save: function (nameList) {
				if (!state.pickSt) return { ok: false };
				state.pickSt = tagPickerApi().setRepos(state.pickSt, nameList);
				return {
					ok: true,
					repos: state.pickSt.repos.map(function (cnt) {
						return { full_name: cnt };
					}),
				};
			},
			changed: function () {
				renderDocPicker();
			},
			close: function () {
				if (state.pickSt) {
					state.pickSt.repoOpen = false;
					renderDocPicker(true);
				}
			},
			connections: function () {
				hidePicker();
				try {
					window.Alpine.store('nav').go('mcp');
				} catch (ev) {
					location.hash = '#p=mcp';
				}
			},
		});
	}
	// After POST /teams attach the picked repos to the new team chat. Cloning can be slow, so the team opens
	// first; failures are reported on the team where Info can retry.
	function linkReposToNewTeam(teamObj, nameList, isQuiet) {
		var sessId = teamObj && teamObj.session_id;
		if (!sessId || !(nameList || []).length) return;
		var other = new FormData();
		other.append('brain', currentBrain());
		other.append('repos', nameList.join(','));
		if (!isQuiet) showNote(tr('gh.cloning')); // isQuiet: a documents note is already showing
		fetch('/github/session/' + qv(sessId) + '/repos', {
			method: 'POST',
			body: other,
			credentials: 'same-origin',
		})
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(
				function (data) {
					if (!data || data.ok === false) {
						showNote((data && data.error) || tr('gh.err_net'));
						return;
					}
					if (state.note === tr('gh.cloning')) showNote('');
					if (currentSession() === sessId) applyRepos(data);
				},
				function () {
					showNote(tr('gh.err_net'));
				},
			);
	}

	var pickerDocDelay = null;
	function pickerDocSearch(textVal) {
		var stateObj = state.pickSt;
		if (!stateObj) return;
		stateObj.docQuery = textVal;
		clearTimeout(pickerDocDelay);
		var wordList = String(textVal || '').trim();
		var sequence = (stateObj.docSeq = (stateObj.docSeq || 0) + 1);
		if (!wordList) {
			stateObj.docResults = [];
			stateObj.docState = 'idle';
			renderDocPicker();
			return;
		}
		stateObj.docState = 'searching';
		renderDocPicker();
		pickerDocDelay = setTimeout(function () {
			request('GET', '/files/search?mode=name&include_dirs=true&limit=20&q=' + qv(wordList))
				.then(
					function (resp) {
						return resp.code === 200 ? resp.j.items || [] : [];
					},
					function () {
						return [];
					},
				)
				.then(function (itemList) {
					if (!state.pickSt || state.pickSt.docSeq !== sequence) return; // stale search, or the box closed
					state.pickSt.docResults = searchLines(itemList);
					state.pickSt.docState = 'done';
					renderDocPicker();
				});
		}, 280);
	}

	function pickerAddDoc(idx) {
		var PICK = tagPickerApi(),
			stateObj = state.pickSt;
		var resp = stateObj && (stateObj.docResults || [])[idx];
		if (!PICK || !resp) return;
		state.pickSt = PICK.addDoc(stateObj, {
			name: resp.name,
			brain_path: resp.path,
			dir: !!resp.dir,
		});
		renderDocPicker();
	}

	function pickerUploadDocs(fileList) {
		var PICK = tagPickerApi();
		if (!PICK || !state.pickSt || !fileList.length) return;
		fileList.slice(0, PICK.DOCS_MAX).forEach(function (fileObj) {
			if (!state.pickSt || (state.pickSt.docs || []).length >= PICK.DOCS_MAX) return;
			var docItem = { name: fileObj.name, path: '', uid: newClientId(), busy: true, err: '' };
			state.pickSt = PICK.addDoc(state.pickSt, docItem);
			uploadFn(fileObj)
				.then(
					function (resp) {
						return resp.code === 200 && resp.j.staged ? resp.j.staged : '';
					},
					function () {
						return '';
					},
				)
				.then(function (stagedList) {
					// The box may have closed, or the file been removed, during the upload.
					if (!state.pickSt || (state.pickSt.docs || []).indexOf(docItem) < 0) return;
					docItem.busy = false;
					docItem.path = stagedList;
					docItem.err = stagedList ? '' : '1';
					renderDocPicker();
				});
		});
		state.pickSt.docsOpen = true;
		renderDocPicker();
	}

	function pickerAddLink() {
		var PICK = tagPickerApi(),
			hostEl = state.pickHost;
		if (!PICK || !state.pickSt) return;
		var field = hostEl && hostEl.querySelector('.tmp-link-input');
		var received = PICK.addLink(state.pickSt, field ? field.value : state.pickSt.linkDraft);
		state.pickSt = received.st;
		if (!received.ok) state.pickSt.linkDraft = field ? field.value : state.pickSt.linkDraft;
		renderDocPicker(true);
		var goBack = hostEl && hostEl.querySelector('.tmp-link-input');
		if (goBack) {
			try {
				goBack.focus({ preventScroll: true });
			} catch (ev) {}
		}
	}

	function submitPickerForm() {
		var PICK = tagPickerApi(),
			stateObj = state.pickSt;
		if (!PICK || !stateObj || !PICK.canSubmit(stateObj)) return;
		if (
			stateObj.mode === 'create' &&
			(stateObj.docs || []).some(function (data) {
				return data.err;
			})
		)
			return pickerFail(tr('teams.pick.doc_fix'));
		stateObj.saving = true;
		stateObj.error = '';
		renderPicker('pick');
		if (stateObj.mode === 'create') {
			var nameText =
				String(stateObj.name || '').trim() || PICK.autoName(stateObj, state.roster || []);
			var docList = PICK.docPayload(stateObj);
			request('POST', '/teams', {
				name: nameText,
				description: stateObj.desc || '',
				members: stateObj.selected.slice(),
				leader_slug: stateObj.leader || '',
				client_req_id: stateObj.reqId,
				attachments: docList.attachments,
				links: docList.links,
			}).then(
				function (resp) {
					if (resp.code !== 200)
						return pickerFail((resp.j && resp.j.error) || tr('teams.err', { e: resp.code }));
					// Created: go straight into the new team's chat with the caret in the composer.
					hidePicker();
					// The team exists either way; documents the server rejected are reported once with where to add them.
					var wasMissed = (resp.j.documents && resp.j.documents.failed) || 0;
					var repoList = (stateObj.repos || []).slice();
					state.focusComposer = true;
					fetchTeams(false).then(function () {
						selectTeam(resp.j.team.team_id);
						if (wasMissed) showNote(tr('teams.pick.docs_partial', { n: wasMissed }));
						linkReposToNewTeam(resp.j.team, repoList, wasMissed > 0);
					});
				},
				function () {
					pickerFail(tr('teams.pick.err_network'));
				},
			);
			return;
		}
		// Adding several people runs one by one; failures stay selected for another try, successes leave the list.
		var teamAtStart = state.activeId,
			isDone = [],
			hasFailed = [],
			lastError = '';
		var nameForSlug = function (slugVal) {
			var item = (state.roster || []).filter(function (it) {
				return it.slug === slugVal;
			})[0];
			return item ? item.name || item.slug : slugVal;
		};
		stateObj.selected
			.slice()
			.reduce(function (part, slugVal) {
				return part.then(function () {
					return request('POST', '/teams/' + qv(teamAtStart) + '/members', { slug: slugVal }).then(
						function (resp) {
							if (resp.code === 200) isDone.push(slugVal);
							else {
								hasFailed.push(slugVal);
								lastError = (resp.j && resp.j.error) || '';
							}
						},
						function () {
							hasFailed.push(slugVal);
							lastError = tr('teams.err_network');
						},
					);
				});
			}, Promise.resolve())
			.then(function () {
				if (state.activeId === teamAtStart) {
					fetchTeam();
				}
				if (!hasFailed.length) {
					hidePicker();
					return;
				}
				state.pickSt = Object.assign({}, stateObj, {
					selected: hasFailed,
					exclude: (stateObj.exclude || []).concat(isDone),
				});
				pickerFail(
					tr('teams.pick.add_partial', {
						done: isDone.map(nameForSlug).join(', ') || '0',
						failed: hasFailed.map(nameForSlug).join(', '),
					}) + (lastError ? ' (' + lastError + ')' : ''),
				);
			});
	}

	function handleClick(ev) {
		var tm = ev.target.closest
			? ev.target.closest('button, [data-team], summary, .tm-scrim, .tmp-scrim')
			: null;
		// Any click outside the pin menu closes it.
		if (
			state.rowMenu &&
			!(ev.target.closest && ev.target.closest('.tm-row-menu')) &&
			!(tm && tm.dataset && tm.dataset.pinTeam)
		) {
			if (!(tm && tm.dataset && tm.dataset.team && state.swallowClick)) hideRowMenu();
		}
		// Outside clicks close the "+" menu and the long-press sheet.
		var isInside = function (selector) {
			return !!(ev.target.closest && ev.target.closest(selector));
		};
		if (state.stripOpen && !isInside('.tm-jobs')) applyStrip(false);
		if (tm && tm.dataset && tm.dataset.strip) {
			applyStrip(!state.stripOpen);
			return;
		}
		// Pill details links (job title, "Open the Jobs tab") close the details after this click is handled,
		// otherwise the redraw removed the button and the click was lost.
		if (
			state.stripOpen &&
			tm &&
			tm.dataset &&
			(tm.dataset.openJobs || tm.dataset.viewTask || tm.dataset.jrOpen) &&
			isInside('.tm-jobs')
		) {
			state.stripOpen = false;
			setTimeout(renderJobs, 0);
		}
		if (state.plusOpen && !isInside('.tm-plus-menu') && !isInside('.tm-plus')) setPlusMenu(false);
		if (
			state.picker !== null &&
			!isInside('.tm-sheet') &&
			Date.now() - (state.sheetAt || 0) > 600
		) {
			state.picker = null;
			renderMessages(false);
		}
		if (!tm || !(state.el.contains(tm) || (state.pickHost && state.pickHost.contains(tm)))) return;
		// NAOTA_CARD buttons also carry data-reply (their words); chat-card.js sends them.
		if (tm.classList && tm.classList.contains('nt-card-btn')) return;
		// "Show more" on an owner message is toggled by chat-acts.js; remember it so redraws keep it open.
		if (tm.classList && tm.classList.contains('clamp-more')) {
			var colMark = tm.closest('.tm-msg');
			var currentUnit = colMark && colMark.querySelector('.utext');
			if (colMark && currentUnit)
				state.unclamped[colMark.getAttribute('data-mid')] =
					currentUnit.classList.contains('clamped');
			return;
		}
		var data = tm.dataset || {};
		if (data.rowMenu) {
			if (state.rowMenu === data.rowMenu) return hideRowMenu(true);
			return showRowMenu(data.rowMenu);
		}
		if (data.renameTeam) {
			state.rowMenu = null;
			state.renaming = data.renameTeam;
			renderList();
			return;
		}
		if (data.tagTeam) {
			state.tagMenu = data.tagTeam;
			state.tagFocus = null;
			renderList();
			return;
		}
		if (tm.classList && tm.classList.contains('cs-proj-cur') && tm.closest('.tm-tagbar')) {
			var colStyle = typeof window !== 'undefined' && window.NaotaChatSide;
			if (colStyle && colStyle.menu)
				colStyle.menu(
					tm,
					tagMenuRows(state.teams, state.tagFilter, function (key) {
						applyTagFilter(key);
						renderList();
					}),
				);
			return;
		}
		if (tm.classList && tm.classList.contains('cs-proj-x') && tm.closest('.tm-tagbar')) {
			applyTagFilter('');
			renderList();
			return;
		}
		if (data.deleteTeam) {
			if (state.rowMenu) hideRowMenu();
			return removeTeam(data.deleteTeam);
		}
		if (data.renameHead) {
			state.renamingHead = true;
			renderHeader();
			return;
		}
		// A click on a Jobs tab control first leaves the archive search box, so the redraw is not held back as
		// typing (Safari keeps focus in the box).
		var typedText = typeof document !== 'undefined' ? document.activeElement : null;
		if (
			typedText &&
			typedText !== tm &&
			typedText.classList &&
			typedText.classList.contains('tm-jb-q') &&
			tm.closest('.tm-side-body')
		)
			typedText.blur();
		if (data.finOpen) {
			state.openFin = state.openFin === data.finOpen ? null : data.finOpen;
			if (state.openFin) fetchJobDetail(state.openFin);
			renderSide(true);
			return;
		}
		if (data.jobFold) {
			state.jobFold[data.jobFold] = data.open !== '1';
			renderSide(true);
			return;
		}
		if (data.jobPage === 'assets') return assetPageNo(Number(data.dir));
		if (data.jobPage) {
			var inArchive = data.jobPage === 'arch';
			var pagedList = inArchive
				? jobsFiltered((state.queue || {}).archived || [], state.archQuery)
				: (state.queue || {}).finished || [];
			var nextVal = clampPageNo(
				clampPageNo(inArchive ? state.archPage : state.finPage, pagedList.length) +
					Number(data.dir),
				pagedList.length,
			);
			if (inArchive) state.archPage = nextVal;
			else state.finPage = nextVal;
			renderSide(true);
			return;
		}
		if (data.repMore) {
			state.fullReport[data.repMore] = !state.fullReport[data.repMore];
			renderSide(true);
			return;
		}
		if (tm.classList.contains('tm-arch-toggle')) {
			state.archOpen = !state.archOpen;
			renderSide(true);
			return;
		}
		if (data.jobArchive) return markJobsSeen([data.jobArchive], 'archived');
		if (data.jobUnarchive) return markJobsSeen([data.jobUnarchive], '');
		if (data.jobDelete) return markJobsSeen([data.jobDelete], 'deleted');
		if (data.jobDeleteAll) {
			var everything = ((state.queue || {}).archived || []).map(function (jobRec) {
				return jobRec.id;
			});
			if (
				!everything.length ||
				!window.confirm(tr('teams.archive_clear_confirm', { n: everything.length }))
			)
				return;
			return markJobsSeen(everything, 'deleted');
		}
		if (data.agentEdit) return showAgentSettings(data.agentEdit);
		// private chat with a member, straight from the team
		if (data.agentChat) {
			if (window.NaotaWorkspace && window.NaotaWorkspace.openCommand)
				window.NaotaWorkspace.openCommand('agent', data.agentChat);
			return;
		}
		if (data.rxToggle) {
			var removeBtn = findMsg(Number(data.rxToggle));
			return postReaction(
				Number(data.rxToggle),
				jobReplies.cornerToggle(removeBtn && removeBtn.reaction),
			);
		}
		if (data.react && data.mid) {
			var current = findMsg(Number(data.mid));
			return postReaction(
				Number(data.mid),
				nextReaction(current && current.reaction && current.reaction.value, data.react),
			);
		}
		if (data.reply) return beginReply(data.reply);
		if (data.copy) return copyMessage(data.copy);
		if (data.typingToggle) {
			state.typingOpen = !state.typingOpen;
			renderTyping();
			return;
		}
		if (data.replyCancel) {
			state.replyTo = null;
			state.pending = null;
			renderComposer();
			var rowIdx = state.el.querySelector('.tm-input');
			if (rowIdx) rowIdx.focus();
			return;
		}
		if (tm.classList.contains('tm-plus')) return setPlusMenu(!state.plusOpen);
		if (data.teamInfo)
			return state.side && state.tab === 'info' ? hideSidePanel() : showSidePanel('info', tm);
		if (data.plusAttach) {
			setPlusMenu(false);
			return pickFiles(addAttachments);
		}
		if (data.plusFolder || data.folderOpen) {
			setPlusMenu(false);
			return showFolderPanel();
		}
		if (data.folderUnpin) return pinFolderForTeam('');
		if (data.ghRemove) return unlinkTeamRepos();
		if (data.plusGithub || data.ghOpen) {
			setPlusMenu(false);
			return showGithubPanel();
		}
		if (data.ghStatus) {
			var groupSet = currentSession();
			if (groupSet && window.NaotaTeamGithub) window.NaotaTeamGithub.openStatus(groupSet);
			return;
		}
		if (data.attX !== undefined) {
			clearAttachments(state.atts.splice(+data.attX, 1));
			renderComposer();
			return;
		}
		if (data.outRetry) {
			var openEl = state.outbox.filter(function (part) {
				return part.cid === data.outRetry;
			})[0];
			if (openEl && openEl.state === 'failed') {
				sendOutboxEntry(openEl);
				renderMessages(false);
			}
			return;
		}
		if (data.outDrop) {
			// Removing an unsent message puts its words back into an empty composer.
			var openDetails = state.outbox.filter(function (part) {
				return part.cid === data.outDrop;
			})[0];
			if (!openDetails) return;
			discardEntry(openDetails, false);
			var optIdx = state.el.querySelector('.tm-input');
			if (optIdx && !optIdx.value.trim() && !state.atts.length && !state.replyTo) {
				optIdx.value = openDetails.typed;
				state.atts = openDetails.atts;
				state.replyTo = openDetails.replyTo;
				state.asJob = openDetails.asJob;
				state.picked = openDetails.picked;
				renderComposer();
			} else clearAttachments(openDetails.atts);
			renderMessages(false);
			return;
		}
		if (data.attRetry !== undefined) {
			var reactAgents = state.atts[+data.attRetry];
			if (reactAgents && reactAgents.file && !reactAgents.busy) {
				beginUpload(reactAgents);
				renderComposer();
			}
			return;
		}
		if (data.asOpen) return showAssets(data.asOpen);
		if (data.asBack) return closeAssetView();
		if (data.asKind) {
			if (!state.assets || state.assets.kind !== data.asKind) showAssets(data.asKind);
			return;
		}
		if (data.infoAddFile) return pickFiles(uploadTeamDocs);
		if (data.infoPick !== undefined) return infoChoice(Number(data.infoPick));
		if (data.infoOpenDir) {
			if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(data.infoOpenDir);
			return;
		}
		if (data.infoDelFile) return postAsset('/files/' + qv(data.infoDelFile) + '/delete');
		if (data.infoDelLink) return postAsset('/links/' + qv(data.infoDelLink) + '/delete');
		if (data.infoDesc) return explainDoc(data.infoDesc, data.ref || '', data.desc || '');
		if (data.infoAddLink) return saveTeamLink();
		if (tm.classList.contains('tm-mic')) return switchMic();
		if (data.insertAt) {
			setPlusMenu(false);
			var indexA = state.el.querySelector('.tm-input');
			if (indexA) {
				var position = indexA.selectionStart != null ? indexA.selectionStart : indexA.value.length;
				var prefix = indexA.value.slice(0, position);
				var addition = (prefix && !/\s$/.test(prefix) ? ' ' : '') + '@';
				indexA.value = prefix + addition + indexA.value.slice(position);
				indexA.focus();
				try {
					indexA.setSelectionRange(position + addition.length, position + addition.length);
				} catch (it) {}
				autoGrow(indexA);
				suggestFn();
				renderHint();
			}
			return;
		}
		if (data.plusSearch) {
			setPlusMenu(false);
			state.searchOpen = true;
			renderHeader();
			var pStr = state.el.querySelector('.tm-search-input');
			if (pStr) pStr.focus();
			return;
		}
		// A long press that just opened the pin menu must not open the team on release.
		if (data.team && state.swallowClick) {
			state.swallowClick = false;
			return;
		}
		if (data.pinTeam) {
			if (state.rowMenu) hideRowMenu();
			return togglePinTeam(data.pinTeam, data.on === '1', state.el.contains(tm) ? tm : null);
		}
		if (data.muteTeam) {
			if (state.rowMenu) hideRowMenu();
			return toggleMute(data.muteTeam, data.on === '1', null);
		}
		if (data.shareTeam) {
			if (state.rowMenu) hideRowMenu();
			return exportTeam(data.shareTeam);
		}
		if (data.team) return selectTeam(data.team);
		if (tm.classList.contains('tm-scrim')) return hideSidePanel();
		if (tm.classList.contains('tm-note-close')) {
			showNote('');
			return;
		}
		if (tm.classList.contains('tm-note-retry')) {
			var runFn = state.noteRetry;
			showNote('');
			if (runFn) runFn();
			return;
		}
		if (tm.classList.contains('tm-adv-sum')) {
			// Remember the open Advanced block across redraws; opening it loads the turn log.
			var detailsEl = tm.parentNode;
			state.advOpen = !(detailsEl && detailsEl.open);
			if (state.advOpen) fetchTurns();
			return;
		}
		if (tm.classList.contains('tm-new')) return showPicker('create', tm);
		if (tm.classList.contains('tm-import')) return importTeamFile();
		if (tm.classList.contains('tm-add-open')) return showPicker('add', tm);
		if (data.pickTag !== undefined) {
			state.pickSt.tag = data.pickTag;
			renderPicker('filter');
			return;
		}
		if (data.pickToggle) {
			pickerToggle(data.pickToggle);
			return;
		}
		if (data.pickLeader) {
			state.pickSt = tagPickerApi().setLeader(state.pickSt, data.pickLeader);
			renderPicker('pick');
			return;
		}
		if (tm.classList.contains('tmp-reload')) {
			fetchRoster().then(function () {
				if (state.pickSt) renderPicker('all');
			});
			renderPicker('filter');
			return;
		}
		if (tm.classList.contains('tmp-desc-sum')) {
			var dayDiff = tm.parentNode;
			if (state.pickSt) state.pickSt.descOpen = !(dayDiff && dayDiff.open);
			return;
		}
		if (tm.classList.contains('tmp-docs-sum')) {
			var dropZone = tm.parentNode;
			if (state.pickSt) state.pickSt.docsOpen = !(dropZone && dropZone.open);
			return;
		}
		if (tm.classList.contains('tmp-doc-upload')) return pickFiles(pickerUploadDocs);
		if (tm.classList.contains('tmp-link-add')) return pickerAddLink();
		if (data.docAdd !== undefined) return pickerAddDoc(Number(data.docAdd));
		if (data.docDel !== undefined) {
			if (state.pickSt) {
				state.pickSt = tagPickerApi().removeDoc(state.pickSt, data.docDel);
				renderDocPicker();
			}
			return;
		}
		if (data.linkDel !== undefined) {
			if (state.pickSt) {
				state.pickSt = tagPickerApi().removeLink(state.pickSt, data.linkDel);
				renderDocPicker();
			}
			return;
		}
		if (tm.classList.contains('tmp-repo-open')) return pickerToggleRepos();
		if (data.repoDel !== undefined) {
			if (state.pickSt) {
				state.pickSt = tagPickerApi().removeRepo(state.pickSt, data.repoDel);
				renderDocPicker();
				pickerMountRepos();
			}
			return;
		}
		if (tm.classList.contains('tmp-cancel')) return hidePicker();
		if (tm.classList.contains('tmp-submit')) return submitPickerForm();
		if (tm.classList.contains('tm-more-teams')) return fetchTeams(true);
		if (tm.classList.contains('tm-back')) {
			state.view = 'list';
			state.side = false;
			if (!state.team) state.activeId = '';
			renderAll(false);
			return;
		}
		if (tm.classList.contains('tm-gear')) {
			if (state.side && state.tab === 'team') return hideSidePanel();
			return showSidePanel('team', tm);
		}
		if (data.openJobs) {
			if (state.side && state.tab === 'jobs') return hideSidePanel();
			return showSidePanel('jobs', tm);
		}
		if (data.openTeam) return showSidePanel('team', tm);
		if (tm.classList.contains('tm-close')) return hideSidePanel();
		if (data.tab) {
			// Pressing Info from the archive returns to Info itself.
			if (data.tab === 'info') state.assets = null;
			state.tab = data.tab;
			state.tabAuto = false;
			renderSide(true);
			renderHeader();
			if (data.tab === 'team')
				fetchAgents().then(function () {
					if (state.side && state.tab === 'team') renderSide();
				});
			// A team that opened on Jobs never loaded its files and links; load them now.
			if (data.tab === 'info') {
				fetchInfo();
				fetchFolder();
			}
			return;
		}
		if (data.expand) {
			state.openMember = state.openMember === data.expand ? null : data.expand;
			renderSide(true);
			return;
		}
		if (data.judgeHint) {
			state.openMember = data.judgeHint;
			return showSidePanel('team', tm);
		}
		if (tm.classList.contains('tm-asjob')) {
			state.asJob = !state.asJob;
			// Switching message type makes a different message; the old client id would return the previous one.
			state.pending = null;
			state.plusOpen = false;
			renderComposer();
			var field = state.el.querySelector('.tm-input');
			if (field) field.focus();
			return;
		}
		if (tm.classList.contains('tm-send')) return sendFn();
		if (tm.classList.contains('tm-older')) return fetchOlder();
		if (data.mention) return chooseMention(data.mention);
		if (data.skill) return chooseSkill(data.skill);
		if (data.unmention) return dropMention(data.unmention);
		if (tm.classList.contains('tm-search-btn')) {
			state.searchOpen = !state.searchOpen;
			if (!state.searchOpen) {
				state.searchResults = null;
				state.searchQuery = '';
			}
			renderHeader();
			var sIdx = state.el.querySelector('.tm-search-input');
			if (sIdx && state.searchOpen) sIdx.focus();
			return;
		}
		if (tm.classList.contains('tm-search-go')) return doSearch();
		if (data.quoteSrc) return gotoQuoted(tm);
		if (data.jump) {
			var hereEl = state.el.querySelector('.tm-msgs [data-mid="' + Number(data.jump) + '"]');
			if (hereEl && hereEl.scrollIntoView) {
				hereEl.scrollIntoView({ block: 'center', behavior: 'smooth' });
				hereEl.classList.add('tm-msg-flash');
				setTimeout(function () {
					hereEl.classList.remove('tm-msg-flash');
				}, 1600);
				return;
			}
			return scrollToMsg(data.jump, data.ts);
		}
		if (tm.classList.contains('tm-jump-back')) {
			state.jumped = null;
			fetchMessages(false);
			return;
		}
		if (tm.classList.contains('tm-at-jump')) return jumpBtn();
		if (tm.classList.contains('tm-filter-clear')) {
			state.filterTask = '';
			renderFilterbar();
			fetchMessages(false);
			return;
		}
		if (tm.dataset && tm.dataset.fbQuality) {
			state.fbQuality = !state.fbQuality;
			renderFilterbar();
			return;
		}
		if (data.reactClose) {
			state.focusBack = state.picker;
			state.picker = null;
			renderMessages(false);
			return;
		}
		if ((data.task && tm.classList.contains('tm-tag')) || data.viewTask) {
			state.filterTask = data.task || data.viewTask;
			if (data.viewTask && window.matchMedia && window.matchMedia('(max-width: 1060px)').matches)
				state.side = false;
			renderSide();
			renderFilterbar();
			fetchMessages(false);
			return;
		}
		if (data.replyAct) return replyAction(data.replyAct, data.slug || '', tm);
		if (data.retry && data.retryKey) {
			var rankKey = data.retry + '|' + data.retryKey;
			if (state.retrying[rankKey]) return;
			state.retrying[rankKey] = true;
			renderMessages(false);
			return request(
				'POST',
				teamPath('/messages/' + qv(data.retry) + '/replies/' + qv(data.retryKey) + '/retry'),
			)
				.then(function (resp) {
					if (resp.code !== 200) {
						delete state.retrying[rankKey];
						showError(resp);
						renderMessages(false);
						return;
					}
					if (!resp.j.retried) {
						delete state.retrying[rankKey];
						showNote(tr('teams.reply.retry_none'));
					}
					// The server accepted Retry: this member's new state unlocks the button without waiting for the socket
					// event.
					(resp.j.replies || []).forEach(function (it) {
						if (it.agent_key === data.retryKey && it.status !== 'error')
							delete state.retrying[rankKey];
					});
					var key = state.msgs.findIndex(function (msg) {
						return Number(msg.id) === Number(data.retry);
					});
					if (key >= 0)
						state.msgs[key] = Object.assign({}, state.msgs[key], { replies: resp.j.replies || [] });
					renderMessages(false);
				})
				.catch(function () {
					delete state.retrying[rankKey];
					showNote(tr('teams.err_network'));
					renderMessages(false);
				});
		}
		if (data.accept)
			return request('POST', teamPath('/messages/' + qv(data.accept) + '/accept')).then(
				function (resp) {
					applyResult(resp);
				},
			);
		if (data.skip) {
			return request('POST', teamPath('/messages/' + qv(data.skip) + '/reject')).then(
				function (resp) {
					if (resp.code !== 200) return showError(resp);
					fetchMessages(false);
				},
			);
		}
		if (data.decision) {
			return request('POST', teamPath('/messages/' + qv(data.decision) + '/decision'), {
				on: data.on === '1',
			}).then(function (resp) {
				if (resp.code !== 200) return showError(resp);
				state.picker = null;
				state.draft = null;
				fetchMessages(false);
				fetchTeam();
			});
		}
		if (tm.classList.contains('tm-pin-toggle')) {
			state.pinsOpen = !state.pinsOpen;
			renderPins();
			return;
		}
		if (data.prio) {
			return request('POST', teamPath('/queue/' + qv(data.prio) + '/priority'), {
				on: data.on === '1',
				expected_queue_version: (state.queue && state.queue.version) || 0,
			}).then(function (resp) {
				applyResult(resp);
			});
		}
		if (data.cancel) {
			var contentType = state.taskTitles[data.cancel] || data.cancel;
			if (
				typeof confirm === 'function' &&
				!confirm(tr('teams.cancel_confirm', { title: contentType }))
			)
				return;
			return request('POST', teamPath('/tasks/' + qv(data.cancel) + '/cancel')).then(
				function (resp) {
					applyResult(resp);
				},
			);
		}
		if (data.apReply) {
			approvalOpenSet(APPROVAL_DRAFT.id === data.apReply ? '' : data.apReply, -1);
			return;
		}
		if (data.apQuote !== undefined && data.ap) {
			approvalOpenSet(data.ap, Number(data.apQuote), 'ask');
			return;
		}
		if (data.apClose) {
			approvalOpenSet('', -1);
			return;
		}
		if (data.apUnquote) {
			keepApprovalDraft();
			APPROVAL_DRAFT.quote = -1;
			renderMessages(false);
			restoreApprovalDraft(true);
			return;
		}
		if (data.apMode) {
			keepApprovalDraft();
			APPROVAL_DRAFT.mode = data.apMode;
			renderMessages(false);
			restoreApprovalDraft(true);
			return;
		}
		if (data.apSug) {
			var areaEl = tm.closest('.tm-ap-rp') && tm.closest('.tm-ap-rp').querySelector('.tm-ap-ta');
			if (areaEl) {
				areaEl.value = (areaEl.value.trim() ? areaEl.value.trim() + ' ' : '') + tr(data.apSug);
				APPROVAL_DRAFT.draft = areaEl.value;
				areaEl.focus();
			}
			return;
		}
		if (data.apSend) return sendApproval(tm, data);
		if (data.apDecide) {
			if (
				data.apDecide === 'revoke' &&
				typeof confirm === 'function' &&
				!confirm(tr('teams.ap.revoke_confirm'))
			)
				return;
			return decideApproval(tm, data.ap, data.apRev, data.apDecide, '');
		}
		if (data.mandateEdit !== undefined) {
			state.mandateEdit = data.mandateEdit === '1';
			renderSide();
			return;
		}
		if (data.accEdit !== undefined) {
			state.accEdit = data.accEdit || null;
			renderSide();
			return;
		}
		if (tm.classList.contains('tm-acc-save')) {
			var attachFile = tm.closest('.tm-acc-form');
			var parsedVal = parseCriteria((attachFile.querySelector('[name="tm-acc-text"]') || {}).value);
			if (parsedVal.bad.length || !parsedVal.criteria.length) {
				showNote(tr('teams.acc.bad', { line: parsedVal.bad[0] || '' }));
				return;
			}
			return request(
				'PUT',
				teamPath('/tasks/' + qv(attachFile.getAttribute('data-acc-task')) + '/acceptance'),
				{
					criteria: parsedVal.criteria,
					fix_rounds: Number((attachFile.querySelector('[name="tm-acc-rounds"]') || {}).value || 2),
				},
			).then(function (resp) {
				if (resp.code !== 200) return showError(resp);
				state.accEdit = null;
				showNote(tr('teams.saved'));
				applyResult(resp, renderSide);
			});
		}
		if (data.accDecide) {
			var apNote = '';
			if (data.accDecide === 'reject') {
				apNote = typeof prompt === 'function' ? prompt(tr('teams.acc.reject_prompt')) : '';
				if (!apNote || !apNote.trim()) return;
			}
			tm.disabled = true;
			// Sends the card's revision and round, so the server refuses a click on an outdated card.
			return request(
				'POST',
				teamPath('/tasks/' + qv(data.acc) + '/acceptance/decide'),
				acceptanceDecisionPayload(data, data.accDecide, apNote),
			)
				.then(function (resp) {
					if (resp.code !== 200) {
						tm.disabled = false;
						showError(resp);
					}
					fetchMessages(false);
					fetchQueue();
				})
				.catch(function () {
					tm.disabled = false;
					showNote(tr('teams.err_network'));
				});
		}
		if (tm.classList.contains('tm-quality-save')) {
			var qualityForm = tm.closest('.tm-quality-form');
			var qualityPolicy = qualityPolicyPayload({
				enabled: qualityForm.querySelector('.tm-quality-enabled').checked,
				limit_migration: qualityForm.querySelector('.tm-quality-migration').value,
				reference_usd: qualityForm.querySelector('.tm-quality-reference').value,
			});
			if (!qualityPolicy.ok) return showNote(tr('teams.quality.invalid'));
			tm.disabled = true;
			return request('PUT', teamPath('/quality-policy'), qualityPolicy.body)
				.then(function (resp) {
					if (resp.code !== 200) {
						tm.disabled = false;
						return showError(resp);
					}
					showNote(tr('teams.saved'));
					fetchTeam();
				})
				.catch(function () {
					tm.disabled = false;
					showNote(tr('teams.err_network'));
				});
		}
		if (tm.classList.contains('tm-template-save')) {
			var teamForm = tm.closest('.tm-template-form');
			var parsedVal = parseCriteria(teamForm.querySelector('.tm-template-criteria').value);
			if (parsedVal.bad.length || !parsedVal.criteria.length) return showNote(tr('teams.acc.bad'));
			tm.disabled = true;
			return request(
				'PUT',
				teamPath('/acceptance-template'),
				qualityTemplatePayload(
					state.team.acceptance_template,
					teamForm.dataset.templateVersion,
					parsedVal.criteria,
				),
			)
				.then(function (resp) {
					if (resp.code !== 200) {
						tm.disabled = false;
						return showError(resp);
					}
					showNote(tr('teams.saved'));
					fetchTeam();
				})
				.catch(function () {
					tm.disabled = false;
					showNote(tr('teams.err_network'));
				});
		}
		if (tm.classList.contains('tm-md-save')) {
			var mandateForm = state.el.querySelector('.tm-md-form');
			if (!mandateForm) return;
			return request('PUT', teamPath('/mandate'), readMandateForm(mandateForm)).then(
				function (resp) {
					if (resp.code !== 200) return showError(resp);
					state.mandateEdit = false;
					showNote(tr('teams.saved'));
					applyResult(resp, renderSide);
				},
			);
		}
		if (data.mandateStatus) {
			if (
				data.mandateStatus === 'revoked' &&
				typeof confirm === 'function' &&
				!confirm(tr('teams.md.revoke_confirm'))
			)
				return;
			return request('POST', teamPath('/mandate/status'), { status: data.mandateStatus }).then(
				function (resp) {
					applyResult(resp, renderSide);
				},
			);
		}
		if (data.oppDecide) {
			tm.disabled = true;
			return request('POST', teamPath('/mandate/opportunities/' + qv(data.opp) + '/decide'), {
				decision: data.oppDecide,
			})
				.then(function (resp) {
					if (resp.code !== 200) {
						tm.disabled = false;
						showError(resp);
					}
					fetchMessages(false);
					fetchQueue();
				})
				.catch(function () {
					tm.disabled = false;
					showNote(tr('teams.err_network'));
				});
		}
		if (data.jrOpen !== undefined) return jobReplyOpen(data.jrOpen, tm);
		if (data.jrMode) {
			keepJobReplyDraft();
			if (JOB_REPLY_DRAFT.mode !== data.jrMode) JOB_REPLY_DRAFT.cid = '';
			JOB_REPLY_DRAFT.mode = data.jrMode;
			renderSide(true);
			restoreJobReplyDraft(true);
			return;
		}
		if (data.jrSug) {
			var jobTextArea = jobReplyBox() && jobReplyBox().querySelector('.tm-jr-ta');
			if (jobTextArea) {
				jobTextArea.value =
					(jobTextArea.value.trim() ? jobTextArea.value.trim() + ' ' : '') + tr(data.jrSug);
				JOB_REPLY_DRAFT.draft = jobTextArea.value;
				jobTextArea.focus();
			}
			return;
		}
		if (data.jrSend) return sendJobReply(tm, data);
		if (data.amend) {
			var atPos = state.taskTitles[data.amend] || data.amend;
			var textVal =
				typeof prompt === 'function' ? prompt(tr('teams.amend_prompt', { title: atPos })) : '';
			if (!textVal || !textVal.trim()) return;
			return request('POST', teamPath('/tasks/' + qv(data.amend) + '/amend'), {
				text: textVal.trim(),
			}).then(function (resp) {
				applyResult(resp);
			});
		}
		if (data.extend) {
			tm.disabled = true;
			return request('POST', teamPath('/tasks/' + qv(data.extend) + '/extend')).then(
				function (resp) {
					if (resp.code !== 200) {
						showError(resp);
						renderJobs();
						fetchQueue();
						return;
					}
					// A paused team only queues jobs; say it must be resumed instead of promising it continues.
					showNote(
						tr(
							state.team && state.team.status === 'paused'
								? 'teams.extended_paused'
								: 'teams.extended',
						),
					);
					applyResult(resp);
				},
			);
		}
		if (data.unblock) {
			return request('POST', teamPath('/tasks/' + qv(data.unblock) + '/unblock'), {
				action: data.action,
			}).then(function (resp) {
				applyResult(resp);
			});
		}
		if (data.teamResume)
			return request('PATCH', teamPath(), { status: 'active' }).then(function (resp) {
				applyResult(resp, renderAll);
			});
		if (data.leader !== undefined && tm.hasAttribute('data-leader')) {
			return request('POST', teamPath('/leader'), { agent_key: data.leader || null }).then(
				function (resp) {
					applyResult(resp, renderAll);
				},
			);
		}
		if (data.remove) {
			var nameStr = displayName(state.team && state.team.members, data.remove);
			if (typeof confirm === 'function' && !confirm(tr('teams.remove_confirm', { name: nameStr })))
				return;
			return request('DELETE', teamPath('/members/' + qv(data.remove))).then(function (resp) {
				state.openMember = null;
				applyResult(resp, renderAll);
			});
		}
		if (tm.closest && tm.closest('.tm-ava-set')) {
			var avatarSet = tm.closest('.tm-ava-set');
			if (tm.hasAttribute('data-aa-upload')) {
				var field = avatarSet.querySelector('[data-aa-file]');
				if (field) field.click();
				return;
			}
			if (tm.hasAttribute('data-aa-zoom')) {
				if (state.team && window.NaotaAvatar && window.NaotaAvatar.zoom)
					window.NaotaAvatar.zoom(state.team.avatar_image, state.team.name);
				return;
			}
			if (tm.hasAttribute('data-aa-unimg')) {
				return request('PATCH', teamPath(), { avatar_image: '' }).then(function (resp) {
					applyResult(resp, renderAll);
				});
			}
		}
		if (data.teamArchive) return changeTeamStatus('archived', tm);
		if (data.teamUnarchive) return changeTeamStatus('active', tm);
		if (tm.classList.contains('tm-caps-save')) return storeCaps();
		if (tm.classList.contains('tm-auth-save')) {
			var seconds = state.el.querySelector('.tm-auth');
			return request('POST', teamPath('/authority'), {
				mode: 'full',
				grant: readGrant(seconds),
			}).then(function (resp) {
				if (resp.code === 200) showNote(tr('teams.saved'));
				applyResult(resp, renderSide);
			});
		}
		if (tm.classList.contains('tm-auth-revoke')) {
			if (typeof confirm === 'function' && !confirm(tr('teams.auth.revoke_confirm'))) return;
			return request('POST', teamPath('/authority'), { mode: 'limited' }).then(function (resp) {
				applyResult(resp, renderSide);
			});
		}
	}

	function findMsg(ident) {
		for (var idx = 0; idx < state.msgs.length; idx++)
			if (Number(state.msgs[idx].id) === ident) return state.msgs[idx];
		return null;
	}

	// Reaction: records feedback only (no turn, no model call). seen_sha is the content the UI shows. The nonce
	// is per action (reactionNonces) so a retry after a drop sends the same one and the server returns current
	// state without duplicating.
	function postReaction(msgId, valueText, reasonList, axisName, commentText) {
		var firstMsg = findMsg(msgId);
		var bodyEl = jobReplies.payload(
			valueText,
			reasonList,
			axisName,
			commentText,
			firstMsg && firstMsg.content_sha,
		);
		var keyName = String(msgId);
		bodyEl.nonce = reactionNonces.take(keyName, bodyEl);
		var retryFn = function () {
			return postReaction(msgId, valueText, reasonList, axisName, commentText);
		};
		return request('POST', teamPath('/messages/' + qv(msgId) + '/reaction'), bodyEl).then(
			function (resp) {
				reactionNonces.settle(keyName, resp.code);
				if (resp.code >= 500)
					return showNote(tr('teams.err', { e: (resp.j && resp.j.error) || resp.code }), retryFn);
				if (resp.code !== 200) return showError(resp);
				var msg = findMsg(msgId);
				if (msg) msg.reaction = resp.j.reaction || null;
				state.focusBack = state.picker;
				state.picker = null;
				renderMessages(false);
			},
			function () {
				reactionNonces.settle(keyName, 0);
				showNote(tr('teams.err_network'), retryFn);
			},
		);
	}

	function readValue(nameText) {
		var it = state.el.querySelector('[name="' + nameText + '"]');
		return it ? it.value : '';
	}

	// Saves one Team tab change by itself. `patchObj` is part of PATCH /teams/{id}. On refusal or offline the
	// tab redraws from saved data and the note explains why.
	function storeTeamPatch(patchObj, inputEl) {
		if (inputEl) inputEl.disabled = true;
		return request('PATCH', teamPath(), patchObj)
			.then(function (resp) {
				if (inputEl) inputEl.disabled = false;
				if (resp.code === 200) showNote(tr('teams.saved'));
				applyResult(resp, renderAll);
			})
			.catch(function () {
				if (inputEl) inputEl.disabled = false;
				showNote(tr('teams.err_network'));
				renderAll();
			});
	}

	function storeTeamField(inputEl) {
		var keyName = inputEl.getAttribute('data-team-field');
		var val = String(inputEl.value || '').trim();
		if (keyName === 'name' && !val) {
			inputEl.value = state.team.name || '';
			return;
		} // a team always has a name
		if (val === String(state.team[keyName] || '').trim()) return;
		var patchObj = {};
		patchObj[keyName] = val;
		storeTeamPatch(patchObj, inputEl);
	}

	function changeTeamStatus(statusVal, inputEl) {
		if (
			statusVal === 'archived' &&
			typeof confirm === 'function' &&
			!confirm(tr('teams.archive_confirm'))
		)
			return;
		storeTeamPatch({ status: statusVal }, inputEl);
	}

	// Builds the POST /caps body from the form (pure, testable under node). readStore(k) returns {checked:
	// bool|null, value: string}; checked null means that cap has no unlimited box. Returns {caps, missing};
	// when an unlimited box was cleared without a number, `missing` lists it and nothing should be sent.
	function capsPayload(curVal, readStore) {
		var capMap = {};
		var missingList = null;
		OWNER_CAP_FIELDS.forEach(function (key) {
			var current = (curVal || {})[key];
			var fileObj = readStore(key) || {};
			if (fileObj.checked === true) {
				if (current !== null) capMap[key] = { unlimited: true };
				return;
			}
			var val = fileObj.value == null ? '' : String(fileObj.value);
			if (val === '' && current === null && fileObj.checked === false && !missingList)
				missingList = key;
			if (val !== '' && (current === null || Number(val) !== Number(current)))
				capMap[key] = Number(val);
		});
		CAP_MODE_FIELDS.forEach(function (key) {
			var fileObj = readStore(key) || {};
			var val = fileObj.value == null ? '' : String(fileObj.value);
			var current = (curVal || {})[key];
			if (val !== '' && Number(val) !== Number(current === undefined ? 1 : current))
				capMap[key] = Number(val);
		});
		return missingList ? { caps: {}, missing: missingList } : { caps: capMap, missing: null };
	}

	// Save flow for limits, DOM-free for tests: form.read(k), ui.note(text), ui.focus(k), ui.post(caps) returns
	// a Promise. A missing number prompts, focuses that field and sends nothing.
	function saveCapsFlow(curVal, readStore, uiObj) {
		var made = capsPayload(curVal, readStore);
		if (made.missing) {
			uiObj.note(tr('teams.cap_need_number', { name: tr(CAP_LABEL_KEYS[made.missing]) }));
			uiObj.focus(made.missing);
			return null;
		}
		if (!Object.keys(made.caps).length) {
			uiObj.note(tr('teams.saved'));
			return null;
		}
		return uiObj.post(made.caps);
	}

	function storeCaps() {
		saveCapsFlow(
			state.team.caps,
			function (key) {
				var boxEl = state.el.querySelector('[name="tm-cap-' + key + '-unl"]');
				return { checked: boxEl ? !!boxEl.checked : null, value: readValue('tm-cap-' + key) };
			},
			{
				note: showNote,
				focus: function (key) {
					var missCount = state.el.querySelector('[name="tm-cap-' + key + '"]');
					if (missCount && missCount.focus) missCount.focus();
				},
				post: function (capMap) {
					return request('POST', teamPath('/caps'), { caps: capMap }).then(function (resp) {
						if (resp.code === 200) showNote(tr('teams.saved'));
						applyResult(resp, renderSide);
					});
				},
			},
		);
	}

	// After picking a team picture: shrink, upload (agent-avatar.js) and attach it; errors show under the
	// button.
	function uploadAvatar(field) {
		var fileObj = field.files && field.files[0];
		field.value = '';
		if (!fileObj || !window.NaotaAvatar) return;
		// Look nodes up on every step: a team event may redraw the form while the crop dialog is open, leaving a
		// kept node detached.
		var node = function (selector) {
			var boxEl = document.querySelector('.tm-ava-set');
			return boxEl && boxEl.querySelector(selector);
		};
		var sayText = function (textVal, invalid) {
			var msgText = node('.aa-upload-msg');
			if (msgText) {
				msgText.textContent = textVal;
				msgText.classList.toggle('loi', !!invalid);
			}
		};
		var button = node('[data-aa-upload]');
		if (button) button.disabled = true;
		sayText('');
		window.NaotaAvatar.uploadImage(fileObj, function () {
			sayText(tr('ws.avatar_uploading'));
		})
			.then(function (nameText) {
				return request('PATCH', teamPath(), { avatar_image: nameText }).then(function (resp) {
					applyResult(resp, renderAll);
				});
			})
			.catch(function (errObj) {
				var other = node('[data-aa-upload]');
				if (other) other.disabled = false;
				// Cancelled in the crop dialog: nothing to report.
				if (window.NaotaAvatar.isCancel && window.NaotaAvatar.isCancel(errObj)) {
					sayText('');
					return;
				}
				sayText(
					errObj && errObj.message && errObj.message !== 'decode' && errObj.message !== 'encode'
						? errObj.message
						: tr('ws.avatar_upload_fail'),
					true,
				);
			});
	}

	function handleChange(ev) {
		if (
			ev.target.hasAttribute &&
			ev.target.hasAttribute('data-work-mode') &&
			state &&
			state.activeId
		) {
			// outside-action switch; the server logs it and posts a line in the chat
			return request('POST', teamPath('/work_mode'), {
				mode: ev.target.getAttribute('data-work-mode'),
			}).then(function (resp) {
				if (resp.code === 200) showNote(tr('teams.saved'));
				applyResult(resp, renderSide);
			});
		}
		if (
			ev.target.hasAttribute &&
			ev.target.hasAttribute('data-aa-file') &&
			ev.target.closest &&
			ev.target.closest('.tm-ava-set')
		) {
			uploadAvatar(ev.target);
			return;
		}
		if (state.pickSt && ev.target.classList && ev.target.classList.contains('tmp-check')) {
			pickerToggle(ev.target.getAttribute('data-pick-slug'));
			return;
		}
		if (state.pickSt && ev.target.classList && ev.target.classList.contains('tmp-leader-pick')) {
			state.pickSt = Object.assign({}, state.pickSt, {
				leader: ev.target.value,
				leaderTouched: true,
			});
			return;
		}
		if (ev.target.name === 'tm-level') {
			applyLevel(Number(ev.target.value), ev.target);
			return;
		}
		if (ev.target.getAttribute && ev.target.getAttribute('data-team-field')) {
			storeTeamField(ev.target);
			return;
		}
		if (ev.target.classList.contains('tm-pause-toggle')) {
			changeTeamStatus(ev.target.checked ? 'paused' : 'active', ev.target);
			return;
		}
		if (ev.target.classList.contains('tm-pin-toggle')) {
			// Pin the team to the top: on success applyResult reloads team and list; on failure the switch reverts,
			// re-enables and reports.
			savePin(
				ev.target,
				function (isOn) {
					return request('POST', teamPath('/pin'), { on: isOn });
				},
				function (resp) {
					applyResult(resp, renderSide);
				},
				function (resp) {
					if (resp && resp.network) showNote(tr('teams.err_network'));
					else showError(resp);
				},
			);
			return;
		}
		if (ev.target.name && /^tm-(auth-(cap|ceil)|cap)-[a-z_]+-unl$/.test(ev.target.name)) {
			// Checking unlimited disables the number field (stored as null plus a flag).
			var numVal = state.el.querySelector('[name="' + ev.target.name.slice(0, -4) + '"]');
			if (numVal) numVal.disabled = ev.target.checked;
			return;
		}
		if (ev.target.classList.contains('tm-managed-toggle')) {
			var mbVal = ev.target;
			var wanted = mbVal.checked;
			mbVal.checked = !wanted;
			mbVal.disabled = true;
			request('POST', teamPath('/members/' + qv(mbVal.getAttribute('data-key')) + '/managed'), {
				on: wanted,
			}).then(function (resp) {
				applyResult(resp, renderSide);
			});
			return;
		}
		if (ev.target.classList.contains('tm-rs-toggle')) {
			var boxEl = ev.target;
			var isOn = boxEl.checked;
			boxEl.checked = !isOn;
			boxEl.disabled = true;
			var RESONANCE_AGENTS = window.NaotaResonanceAgent;
			var part =
				RESONANCE_AGENTS && RESONANCE_AGENTS.toggleAgent
					? RESONANCE_AGENTS.toggleAgent(boxEl.getAttribute('data-slug'), isOn)
					: request('POST', '/resonance/agents/toggle', {
							slug: boxEl.getAttribute('data-slug'),
							enabled: isOn,
						}).then(function (resp) {
							return { ok: resp.code === 200, error: resp.j && resp.j.error };
						});
			part.then(function (result0) {
				if (!result0 || !result0.ok)
					showNote(tr('teams.err', { e: (result0 && result0.error) || '?' }));
				fetchTeam();
			});
		}
	}

	// Likely next message shown grey in the empty box after an assistant answers; Tab or ">" accepts it, Right
	// Arrow takes one word, and it adapts while the owner types. Shared chat-suggest.js controller.
	var suggestTeams = null,
		suggestDelay = null,
		suggestionsFor = 0;
	function nextSuggestion() {
		if (!suggestTeams && typeof window !== 'undefined' && window.NaotaSuggest) {
			suggestTeams = window.NaotaSuggest.attach({
				input: function () {
					return state && state.el ? state.el.querySelector('.tm-input') : null;
				},
				composing: function () {
					return !!(state && state.composing && state.composing());
				},
				maxHeight: function () {
					return INPUT_MAX_HEIGHT;
				},
				quiet: function () {
					return !!(state && state.dictState && state.dictState !== 'idle');
				},
			});
		}
		return suggestTeams;
	}
	function clearNextSuggestion() {
		clearTimeout(suggestDelay);
		suggestionsFor = 0;
		if (suggestTeams) suggestTeams.clear();
	}
	// Asked shortly after the last assistant message so a team answering in turns gets one suggestion at the
	// end.
	function queueNextSuggestion(msgId) {
		clearTimeout(suggestDelay);
		suggestDelay = setTimeout(function () {
			var suggestion = nextSuggestion();
			if (!suggestion || !state || !state.team || (state.typing || []).length || state.filterTask)
				return;
			var lastItem = state.msgs[state.msgs.length - 1];
			if (
				!lastItem ||
				Number(lastItem.id) !== Number(msgId) ||
				lastItem.author_kind !== 'agent' ||
				suggestionsFor === Number(msgId)
			)
				return;
			suggestionsFor = Number(msgId);
			var teamObj = state.activeId;
			var context = state.msgs
				.slice(-6)
				.filter(function (msg) {
					return msg.author_kind === 'owner' || msg.author_kind === 'agent';
				})
				.map(function (msg) {
					var nameText =
						msg.author_kind === 'agent' ? displayName(state.team.members, msg.author_ref) : '';
					return {
						role: msg.author_kind === 'owner' ? 'user' : 'assistant',
						text:
							(nameText ? nameText + ': ' : '') + String(msg.content == null ? '' : msg.content),
					};
				});
			suggestion.request(context).then(function () {
				if (!state || state.activeId !== teamObj) clearNextSuggestion();
			});
		}, 2500);
	}

	function handleKey(ev) {
		// Job reply box: Ctrl/Cmd+Enter sends, Escape closes.
		if (ev.target.classList && ev.target.classList.contains('tm-jr-ta')) {
			if (ev.key === 'Escape') {
				ev.preventDefault();
				jobReplyOpen('');
				return;
			}
			if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
				ev.preventDefault();
				var jobBtn = jobReplyBox() && jobReplyBox().querySelector('[data-jr-send]');
				if (jobBtn && !jobBtn.disabled) jobBtn.click();
			}
			return;
		}
		// Approval reply box: Ctrl/Cmd+Enter sends, Escape closes.
		if (ev.target.classList && ev.target.classList.contains('tm-ap-ta')) {
			if (ev.key === 'Escape') {
				ev.preventDefault();
				approvalOpenSet('', -1);
				return;
			}
			if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
				ev.preventDefault();
				var sbVal =
					ev.target.closest('.tm-ap-rp') &&
					ev.target.closest('.tm-ap-rp').querySelector('[data-ap-send]');
				if (sbVal && !sbVal.disabled) sbVal.click();
				return;
			}
			return;
		}
		if (ev.key === 'Escape' && state.stripOpen) {
			applyStrip(false);
			var pillEl = state.el.querySelector('.tm-jobs .bg-pill');
			if (pillEl) pillEl.focus();
			return;
		}
		if (
			ev.target.classList &&
			ev.target.classList.contains('tm-search-input') &&
			ev.key === 'Enter'
		) {
			ev.preventDefault();
			doSearch();
			return;
		}
		if (ev.key === 'Escape' && state.pickSt) {
			hidePicker();
			return;
		}
		// Archive search: Enter searches now; Escape clears, then leaves the archive.
		if (ev.target.classList && ev.target.classList.contains('tm-as-q') && state.assets) {
			if (ev.key === 'Enter') {
				ev.preventDefault();
				clearTimeout(assetSearchTimer);
				state.assets.q = ev.target.value;
				state.assets.page = 0;
				fetchAssets();
				return;
			}
			if (ev.key === 'Escape') {
				ev.preventDefault();
				if (ev.target.value) {
					ev.target.value = '';
					assetQuery('');
				} else closeAssetView();
				return;
			}
		}
		if (ev.target.classList && ev.target.classList.contains('tm-input') && handleSuggestKey(ev))
			return;
		if (
			ev.target.classList &&
			ev.target.classList.contains('tm-input') &&
			suggestTeams &&
			suggestTeams.onKeydown(ev)
		)
			return;
		// Enter in the link box adds the link; in the file search it does nothing so it never triggers Create.
		if (
			ev.target.classList &&
			ev.target.classList.contains('tmp-link-input') &&
			ev.key === 'Enter'
		) {
			ev.preventDefault();
			pickerAddLink();
			return;
		}
		if (
			ev.target.classList &&
			ev.target.classList.contains('tmp-doc-search') &&
			ev.key === 'Enter'
		) {
			ev.preventDefault();
			return;
		}
		if (
			ev.target.classList &&
			ev.target.classList.contains('tmp-name-input') &&
			ev.key === 'Enter'
		) {
			ev.preventDefault();
			var searchVal = state.pickHost && state.pickHost.querySelector('.tmp-search-input');
			if (searchVal) searchVal.focus();
			return;
		}
		if (ev.key === 'Escape' && state.rowMenu) {
			hideRowMenu(true);
			return;
		}
		if (ev.target.classList && ev.target.classList.contains('tm-rename-input')) {
			if (ev.key === 'Enter' && !ev.isComposing && ev.keyCode !== 229) {
				ev.preventDefault();
				storeRename(ev.target.getAttribute('data-rename-for'), ev.target.value);
			} else if (ev.key === 'Escape') {
				ev.preventDefault();
				state.renaming = '';
				state.renamingHead = false;
				renderList();
				renderHeader();
			}
			return;
		}
		if (ev.key === 'Escape' && state.plusOpen) {
			setPlusMenu(false);
			var progressBar = state.el.querySelector('.tm-plus');
			if (progressBar) progressBar.focus();
			return;
		}
		if (ev.key === 'Escape' && state.picker !== null) {
			state.focusBack = state.picker;
			state.picker = null;
			renderMessages(false);
			return;
		}
		if (
			ev.key === 'Escape' &&
			state.replyTo &&
			ev.target.classList &&
			ev.target.classList.contains('tm-input')
		) {
			state.replyTo = null;
			state.pending = null;
			renderComposer();
			var rowIdx = state.el.querySelector('.tm-input');
			if (rowIdx) rowIdx.focus();
			return;
		}
		if (ev.key === 'Escape' && state.side) {
			hideSidePanel();
			return;
		}
		// Enter rules match the main chat: never during IME composition, and touch screens keep Enter as newline.
		var acts = msgActions();
		// While recording, focus usually sits on the mic button; Enter there sends too.
		var handleMic =
			state.dictState !== 'idle' && ev.target.classList && ev.target.classList.contains('tm-mic');
		if (
			ev.target.classList &&
			(handleMic || ev.target.classList.contains('tm-input')) &&
			acts &&
			acts.enterSends(ev, state.composing && state.composing())
		) {
			ev.preventDefault();
			sendFn();
		}
	}

	function handleInput(ev) {
		if (ev.target.classList.contains('tm-ap-ta')) {
			APPROVAL_DRAFT.draft = ev.target.value;
			return;
		}
		if (ev.target.classList.contains('tm-jr-ta')) {
			JOB_REPLY_DRAFT.draft = ev.target.value;
			return;
		}
		if (ev.target.classList.contains('tm-jb-q')) {
			state.archQuery = ev.target.value;
			state.archPage = 0;
			renderArchive();
			return;
		}
		if (state.pickSt && ev.target.classList.contains('tmp-search-input')) {
			state.pickSt.query = ev.target.value;
			renderPicker('filter');
			return;
		}
		if (state.pickSt && ev.target.classList.contains('tmp-name-input')) {
			state.pickSt.name = ev.target.value;
			return;
		}
		if (state.pickSt && ev.target.classList.contains('tmp-desc-input')) {
			state.pickSt.desc = ev.target.value;
			return;
		}
		if (state.pickSt && ev.target.classList.contains('tmp-doc-search')) {
			pickerDocSearch(ev.target.value);
			return;
		}
		if (state.pickSt && ev.target.classList.contains('tmp-link-input')) {
			state.pickSt.linkDraft = ev.target.value;
			return;
		}
		if (ev.target.classList.contains('tm-info-fsearch')) {
			infoQuery(ev.target.value);
			return;
		}
		if (ev.target.classList.contains('tm-as-q')) {
			assetQuery(ev.target.value);
			return;
		}
		if (ev.target.classList.contains('tm-input')) {
			state.pending =
				state.pending && (state.pending.typed || state.pending.text) === ev.target.value.trim()
					? state.pending
					: null;
			autoGrow(ev.target);
			suggestFn();
			renderHint();
			if (suggestTeams) suggestTeams.onInput();
		}
	}

	var refreshDelay = null,
		refreshOpenTeam = '';
	function handleTeamEvent(evt) {
		if (!state || !state.el || !state.el.isConnected) return;
		var data = (evt && evt.detail) || {};
		if (data.type === 'team_resync') {
			// Socket reconnected: reload what arrived while disconnected.
			fetchTeams(false);
			if (state.activeId) {
				fetchMessages(false);
				fetchQueue();
				fetchTeam();
			}
			return;
		}
		if (data.type === 'team_typing') {
			if (data.team_id === state.activeId) {
				state.typing = data.typing || [];
				renderTyping();
			}
			return;
		}
		if (data.type === 'team_state' && data.deleted && data.team_id === state.activeId)
			dropClosed(data.team_id);
		if (data.type === 'team_replies' && data.team_id === state.activeId) {
			// Reply outcome changed: redraw the messages only.
			var key = state.msgs.findIndex(function (msg) {
				return Number(msg.id) === Number(data.message_id);
			});
			if (key >= 0) {
				state.msgs[key] = Object.assign({}, state.msgs[key], { replies: data.replies || [] });
				(data.replies || []).forEach(function (it) {
					if (it.status !== 'error') delete state.retrying[data.message_id + '|' + it.agent_key];
				});
				renderMessages(false);
			}
			return;
		}
		// a message landing in the visible team is read; tell the server so badges clear everywhere
		if (
			data.type === 'team_message' &&
			data.team_id === state.activeId &&
			data.message &&
			data.message.author_kind !== 'owner'
		)
			readLater();
		if (data.type === 'team_message' && data.team_id === state.activeId && data.message) {
			var idx = state.msgs.findIndex(function (msg) {
				return Number(msg.id) === Number(data.message.id);
			});
			// Events without reactions (relabel, job result) keep the reactions already known.
			var nameStr = data.message;
			if (idx >= 0 && !('reaction' in nameStr))
				nameStr = Object.assign({}, nameStr, { reaction: state.msgs[idx].reaction });
			if (idx >= 0 && !('agent_reactions' in nameStr) && state.msgs[idx].agent_reactions) {
				nameStr = Object.assign({}, nameStr, { agent_reactions: state.msgs[idx].agent_reactions });
			}
			if (idx >= 0 && !('replies' in nameStr) && state.msgs[idx].replies)
				nameStr = Object.assign({}, nameStr, { replies: state.msgs[idx].replies });
			// In the job-filtered view only redraw messages already shown; new ones are not inserted there.
			if (idx >= 0)
				state.msgs[idx] = state.filterTask ? Object.assign({}, state.msgs[idx], nameStr) : nameStr;
			// A message not on screen is appended only if newer than the latest shown, so updates to unloaded old
			// messages do not land at the bottom.
			else if (
				!state.filterTask &&
				(state.jumped === null || state.jumped === undefined) &&
				(!state.msgs.length || Number(nameStr.id) > Number(state.msgs[state.msgs.length - 1].id))
			) {
				state.msgs.push(nameStr);
				scheduleReveal(nameStr);
			}
			if (idx >= 0 || !state.filterTask) renderMessages(false);
			// New message while reading higher up: the jump button becomes "New messages".
			if (idx < 0 && state.scroll && !state.scroll.stuck()) scrollToLatest(false);
			if (idx < 0 && nameStr.author_kind === 'agent') queueNextSuggestion(nameStr.id);
		}
		// team_read only touches the unread badge; it used to trigger the heaviest reloads after every switch.
		// Merged events keep the team refetch if any asked for it.
		if (data.type !== 'team_read' && data.team_id === state.activeId)
			refreshOpenTeam = data.team_id;
		clearTimeout(refreshDelay);
		refreshDelay = setTimeout(function () {
			var isFull = !!refreshOpenTeam && !!state && refreshOpenTeam === state.activeId;
			refreshOpenTeam = '';
			fetchTeams(false);
			if (isFull) {
				fetchQueue();
				fetchTeam();
			}
		}, 300);
	}

	// Leaving the page (console.js _pageLeave): close panels and timers; the next visit rebuilds from scratch.
	function leave() {
		rememberTeam();
		clearTimeout(refreshDelay);
		if (columnResize()) columnResize().miniTip.hide();
		if (state && state.pickSt) hidePicker();
		if (state) {
			state.side = false;
			state.picker = null;
			endMic();
			haltReveal();
			if (state.unpress) {
				state.unpress();
				state.unpress = null;
			}
			if (state.unswipe) {
				state.unswipe();
				state.unswipe = null;
			}
			if (state.uncard) {
				state.uncard();
				state.uncard = null;
			}
		}
	}

	// ---- column widths ---- Drag column edges like on the Partners page; narrow enough, the list folds to a
	// strip of team pictures (hover shows a card) and the side panel folds away. Uses col-resize.js (attach
	// with snap/collapse, miniTip).
	var LIST_COMPACT_WIDTH = 72; // matches the Partners page avatar strip (workspace.js MINI_W)

	function columnResize() {
		return typeof window !== 'undefined' ? window.NaotaColResize : null;
	}

	function listResizeConfig(pageEl) {
		var COL_RESIZE = columnResize();
		var sidePanel = function () {
			var it = pageEl.querySelector('.tm-side');
			return it && !it.hidden ? it.getBoundingClientRect().width : 0;
		};
		return {
			host: pageEl,
			varName: '--tm-list-w',
			key: 'naota_tm_list_w',
			min: 220,
			max: 480,
			edge: 'right',
			label: 'teams.resize_list',
			keep: 420,
			total: function () {
				return pageEl.clientWidth;
			},
			other: sidePanel,
			snap: {
				below: COL_RESIZE.FOLD_AT(220),
				to: LIST_COMPACT_WIDTH,
				onSnap: function (isOn) {
					pageEl.classList.toggle('tm-mini', !!isOn);
					if (!isOn) COL_RESIZE.miniTip.hide();
				},
			},
		};
	}

	function sideResizeConfig(pageEl) {
		var COL_RESIZE = columnResize();
		var listEl = function () {
			var it = pageEl.querySelector('.tm-list');
			return it ? it.getBoundingClientRect().width : 0;
		};
		return {
			host: pageEl,
			varName: '--tm-side-w',
			key: 'naota_tm_side_w',
			min: 300,
			max: 640,
			edge: 'left',
			label: 'teams.resize_side',
			keep: 420,
			total: function () {
				return pageEl.clientWidth;
			},
			other: listEl,
			collapse: {
				below: COL_RESIZE.FOLD_AT(300),
				run: function () {
					hideSidePanel();
				},
			},
		};
	}

	function wireListResize() {
		var COL_RESIZE = columnResize(),
			pageEl = state.el.querySelector('.tm-page'),
			listEl = state.el.querySelector('.tm-list');
		if (!COL_RESIZE || !pageEl || !listEl) return;
		var opt = listResizeConfig(pageEl);
		COL_RESIZE.apply(opt);
		COL_RESIZE.attach(listEl, opt);
	}

	// The side panel content is redrawn whole, so its handle is reattached after each draw (attach ignores
	// duplicates).
	function wireSideResize(sidePanel) {
		var COL_RESIZE = columnResize(),
			pageEl = state.el.querySelector('.tm-page');
		if (!COL_RESIZE || !pageEl || !sidePanel || sidePanel.hidden) return;
		var opt = sideResizeConfig(pageEl);
		COL_RESIZE.apply(opt);
		COL_RESIZE.attach(sidePanel, opt);
	}

	// Card beside a team picture in strip mode: name, time, last line and badge.
	function miniCardMarkup(rowEl) {
		var COL_RESIZE = columnResize(),
			pageEl = state.el.querySelector('.tm-page');
		if (!COL_RESIZE || !pageEl || !pageEl.classList.contains('tm-mini')) return;
		var avatarEl = rowEl.querySelector('.tm-gava, .tm-ava');
		var txtVal = function (selector) {
			var it = rowEl.querySelector(selector);
			return it ? it.textContent.trim() : '';
		};
		var badgeEl = rowEl.querySelector('.tm-team-bottom .tm-badge');
		// Same job-state colours as elsewhere (needs you red, running blue).
		var stateObj = badgeEl
			? badgeEl.classList.contains('tm-badge-owner')
				? 'need'
				: badgeEl.classList.contains('tm-badge-run')
					? 'run'
					: ''
			: '';
		// without a job state the card shows the unread count
		var unVal = rowEl.querySelector('.tm-team-bottom .tm-unread');
		COL_RESIZE.miniTip.show(rowEl, {
			ava: avatarEl ? avatarEl.outerHTML : '',
			name: txtVal('.tm-team-name'),
			time: txtVal('.tm-team-time'),
			sub: txtVal('.tm-team-sub'),
			stText: badgeEl ? badgeEl.textContent.trim() : unVal ? unVal.getAttribute('title') : '',
			st: badgeEl ? stateObj : unVal ? 'need' : '',
		});
	}

	// Create and Import stay on one row. When the column lacks room for both labels the bar gets .tm-chi-icon
	// and shows icons only (title keeps the name). Measured at runtime because font and language decide the
	// width.
	function fitTagBar() {
		var barEl = state && state.el && state.el.querySelector('.tm-list-bar');
		if (!barEl) return;
		barEl.classList.remove('tm-chi-icon');
		if (barEl.clientWidth && barEl.scrollWidth > barEl.clientWidth + 1)
			barEl.classList.add('tm-chi-icon');
	}
	function watchTagBar() {
		var listEl = state && state.el && state.el.querySelector('.tm-list');
		if (!listEl) return;
		fitTagBar();
		if (typeof ResizeObserver === 'function') {
			state.barRO = new ResizeObserver(fitTagBar);
			state.barRO.observe(listEl);
		}
	}

	function render(node) {
		if (state && state.scroll) state.scroll.detach();
		if (state && state.barRO) state.barRO.disconnect();
		state = freshNow(node);
		shellEl();
		watchTagBar();
		var COLUMN_STATE = typeof window !== 'undefined' && window.NaotaChatScroll;
		var msgsEl = node.querySelector('.tm-msgs');
		state.scroll =
			COLUMN_STATE && msgsEl
				? COLUMN_STATE.attach(msgsEl, {
						buttonClass: 'nt-new-msg tm-new-msg',
						msg: '.tm-msg',
						hold: '.tm-hacts:hover, .tm-rx:hover',
						key: 'data-mid',
						followLoads: true,
					})
				: null;
		// Nearing the top loads the next older page.
		if (msgsEl) msgsEl.addEventListener('scroll', handleMsgsScroll, { passive: true });
		state.atBtn = document.createElement('button');
		state.atBtn.type = 'button';
		state.atBtn.className = 'tm-at-jump';
		wireListResize();
		node.addEventListener('mouseover', function (ev) {
			var rowEl = ev.target.closest && ev.target.closest('.tm-team');
			if (rowEl && !rowEl.contains(ev.relatedTarget)) miniCardMarkup(rowEl);
		});
		node.addEventListener('mouseout', function (ev) {
			var rowEl = ev.target.closest && ev.target.closest('.tm-team');
			if (rowEl && !rowEl.contains(ev.relatedTarget) && columnResize())
				columnResize().miniTip.hide();
		});
		node.addEventListener('focusin', function (ev) {
			if (ev.target.classList && ev.target.classList.contains('tm-team')) miniCardMarkup(ev.target);
		});
		node.addEventListener('focusout', function (ev) {
			if (ev.target.classList && ev.target.classList.contains('tm-team') && columnResize())
				columnResize().miniTip.hide();
		});
		node.addEventListener('click', handleClick);
		node.addEventListener('change', handleChange);
		node.addEventListener('input', handleInput);
		node.addEventListener('keydown', handleKey);
		var attachCtl = msgActions();
		state.composing =
			attachCtl && attachCtl.trackComposition ? attachCtl.trackComposition(node) : null;
		// paste and drop belong to this team, not the hidden main chat
		node.setAttribute('data-localdrop', '');
		node.addEventListener('paste', handlePaste);
		node.addEventListener('dragenter', handleDragEnter);
		node.addEventListener('dragover', handleDragOver);
		node.addEventListener('dragleave', handleDragLeave);
		node.addEventListener('drop', handleDrop);
		// Leaving an inline rename saves it (unless a redraw already removed the box).
		node.addEventListener('focusout', function (ev) {
			var it = ev.target;
			if (!it.classList || !it.classList.contains('tm-rename-input')) return;
			setTimeout(function () {
				if (!it.isConnected || it === document.activeElement) return;
				if (state.renaming || state.renamingHead)
					storeRename(it.getAttribute('data-rename-for'), it.value);
			}, 0);
		});
		// Phone: long press on a team row opens Pin / Unpin. Message long press (msg-press.js) and swipe to reply
		// (msg-swipe.js) are bound below.
		var holdTimer = null,
			hoverX = 0,
			hoverY = 0,
			heldItems = false;
		var cancelHold = function () {
			clearTimeout(holdTimer);
			holdTimer = null;
		};
		node.addEventListener('pointerdown', function (ev) {
			state.swallowClick = false;
			if (ev.pointerType === 'mouse') return; // mice have hover buttons; a held mouse selects text
			// Long press a row: open its pin menu and swallow the click fired on release.
			var rowEl = ev.target.closest && ev.target.closest('.tm-team');
			if (!rowEl) return;
			cancelHold();
			hoverX = ev.clientX;
			hoverY = ev.clientY;
			holdTimer = setTimeout(function () {
				holdTimer = null;
				heldItems = true;
				state.swallowClick = true;
				showRowMenu(rowEl.getAttribute('data-team'));
			}, 500);
		});
		// After a long press opened the menu, suppress the native touch context menu.
		node.addEventListener('contextmenu', function (ev) {
			if (heldItems) {
				ev.preventDefault();
				heldItems = false;
				return;
			}
			// Right click on a row (desktop): pin menu instead of the browser menu.
			var rowEl = ev.target.closest && ev.target.closest('.tm-team');
			if (rowEl) {
				ev.preventDefault();
				showRowMenu(rowEl.getAttribute('data-team'));
			}
		});
		node.addEventListener('pointermove', function (ev) {
			if (holdTimer && (Math.abs(ev.clientX - hoverX) > 10 || Math.abs(ev.clientY - hoverY) > 10))
				cancelHold();
		});
		node.addEventListener('pointerup', cancelHold);
		['pointercancel', 'pointerleave'].forEach(function (cnt) {
			node.addEventListener(cnt, cancelHold);
		});
		// Phone: swipe a message left to reply (msg-swipe.js, same gesture as the main chat). NAOTA_CARD buttons
		// answer in this team (chat-card.js).
		var CARD_UI = typeof window !== 'undefined' && window.NaotaCard;
		if (CARD_UI && CARD_UI.onSend)
			state.uncard = CARD_UI.onSend(node, function (textVal, button) {
				sendReplyFromCard(button, textVal);
			});
		var SWIPE = typeof window !== 'undefined' && window.NaotaMsgSwipe;
		if (SWIPE) {
			state.unswipe = SWIPE.bind(node, {
				selector: '.tm-msg',
				bubble: '.tm-bubble',
				can: function (msg) {
					return !msg.classList.contains('is-sheet') && !msg.classList.contains('tm-msg-pending');
				},
				run: function (msg) {
					beginReply(msg.getAttribute('data-mid'));
				},
			});
		}
		// Phone: hold a message for the msg-press.js menu: emoji above the finger and Reply / Copy / Pin below.
		var MSG_PRESS = typeof window !== 'undefined' && window.NaotaMsgPress;
		if (MSG_PRESS) {
			state.unpress = MSG_PRESS.bind(node, {
				selector: '.tm-msg',
				bubble: '.tm-bubble',
				holdOn: '.tm-rx-btn',
				emoji: REACTIONS,
				canReact: function (msg) {
					return msg.classList.contains('tm-msg-agent');
				},
				current: function (msg) {
					var it = findMsg(Number(msg.getAttribute('data-mid')));
					return it && it.reaction && it.reaction.value !== 'none' ? it.reaction.value : '';
				},
				react: function (msg, valueText) {
					var msgId = Number(msg.getAttribute('data-mid'));
					var it = findMsg(msgId);
					postReaction(msgId, nextReaction(it && it.reaction && it.reaction.value, valueText));
				},
				actions: function (msg) {
					var msgId = msg.getAttribute('data-mid');
					var it = findMsg(Number(msgId));
					if (!it) return [];
					var result = [
						{
							icon: 'reply',
							label: tr('teams.msg_reply'),
							run: function () {
								beginReply(msgId);
							},
						},
						{
							icon: 'copy',
							label: tr('teams.copy'),
							run: function () {
								copyMessage(msgId);
							},
						},
					];
					if (!(it.meta || {}).decision) {
						result.push({
							icon: 'pin',
							label: tr('teams.decision_pin'),
							run: function () {
								request('POST', teamPath('/messages/' + qv(msgId) + '/decision'), {
									on: true,
								}).then(function (resp) {
									if (resp.code !== 200) return showError(resp);
									fetchMessages(false);
								});
							},
						});
					}
					return result;
				},
			});
		}
		renderAll(false);
		fetchTeams(false);
	}

	if (typeof window !== 'undefined' && window.addEventListener) {
		window.addEventListener('naota:team-event', handleTeamEvent);
		// returning to the tab with a team open marks new arrivals read
		if (typeof document !== 'undefined' && document.addEventListener)
			document.addEventListener('visibilitychange', handleVisible);
		// Tag order changed here or in another tab: redraw the list and tag bar. The listener after it reloads
		// members when Auto is toggled elsewhere.
		window.addEventListener('naota:order-changed', function () {
			if (state && state.el && state.el.isConnected) renderList();
		});
		window.addEventListener('naota:resonance-agents-changed', function () {
			if (!state || !state.el || !state.el.isConnected || !state.activeId) return;
			fetchTeam();
			if (state.side && state.tab === 'team')
				fetchAgents().then(function () {
					if (state.side && state.tab === 'team') renderSide();
				});
		});
	}

	var publicApi = {
		render: render,
		leave: leave,
		open: open,
		teamListHtml: teamListHtml,
		messageHtml: messageHtml,
		queueHtml: queueHtml,
		jobStripHtml: jobStripHtml,
		filterbarHtml: filterbarHtml,
		stripState: stripState,
		defaultTab: defaultTab,
		ownerSaidAt: ownerSaidAt,
		sideTabsHtml: sideTabsHtml,
		blockedAction: blockedAction,
		approvalCardHtml: approvalCardHtml,
		apDueText: apDueText,
		apShortRef: apShortRef,
		workModeHtml: workModeHtml,
		mandateHtml: mandateHtml,
		opportunityCardHtml: opportunityCardHtml,
		readMandateForm: readMandateForm,
		parseCriteria: parseCriteria,
		acceptanceCardHtml: acceptanceCardHtml,
		acceptanceDecisionPayload: acceptanceDecisionPayload,
		qualityPolicyHtml: qualityPolicyHtml,
		qualityPolicyPayload: qualityPolicyPayload,
		qualityTemplatePayload: qualityTemplatePayload,
		qualityUsageHtml: qualityUsageHtml,
		taskQualityHtml: taskQualityHtml,
		jobsChip: jobsChip,
		jobsChipHtml: jobsChipHtml,
		timeShort: timeShort,
		mentionMatches: mentionMatches,
		mentionsFromText: mentionsFromText,
		mentionScan: mentionScan,
		removeMention: removeMention,
		callsHtml: callsHtml,
		foldName: foldName,
		emailBefore: emailBefore,
		composerHint: composerHint,
		newClientId: newClientId,
		membersHtml: membersHtml,
		memberModelText: memberModelText,
		atPending: atPending,
		atJumpHtml: atJumpHtml,
		settingsFormHtml: settingsFormHtml,
		dangerZoneHtml: dangerZoneHtml,
		capsFormHtml: capsFormHtml,
		capsPayload: capsPayload,
		saveCapsFlow: saveCapsFlow,
		teamTabHtml: teamTabHtml,
		limitsHtml: limitsHtml,
		levelOf: levelOf,
		grantFor: grantFor,
		teamAvatarHtml: teamAvatarHtml,
		savePin: savePin,
		pinTeamWith: pinTeamWith,
		noteHtml: noteHtml,
		levelsHtml: levelsHtml,
		turnsHtml: turnsHtml,
		bannersHtml: bannersHtml,
		reactCornerHtml: reactCornerHtml,
		reactBarHtml: reactBarHtml,
		sheetHtml: sheetHtml,
		hoverActsHtml: hoverActsHtml,
		bodyHtml: bodyHtml,
		skillSplit: skillSplit,
		skillCall: skillCall,
		listSync: listSync,
		pendingHtml: pendingHtml,
		copyTextOf: copyTextOf,
		fileChipHtml: fileChipHtml,
		uploadError: uploadError,
		pickFiles: pickFiles,
		plainPreview: plainPreview,
		previewText: previewText,
		nextReaction: nextReaction,
		REACTIONS: REACTIONS,
		authorityHtml: authorityHtml,
		readGrant: readGrant,
		searchResultsHtml: searchResultsHtml,
		replyStatusHtml: replyStatusHtml,
		headLine: headLine,
		typingHtml: typingHtml,
		pinsHtml: pinsHtml,
		markMentions: markMentions,
		replyRefHtml: replyRefHtml,
		allTags: allTags,
		filterTeams: filterTeams,
		tagBarHtml: tagBarHtml,
		tagMenuRows: tagMenuRows,
		tagPickRows: tagPickRows,
		lastWorkedTeam: lastWorkedTeam,
		TAG_NONE: TAG_NONE,
		unreadHtml: unreadHtml,
		jobReplyPayload: jobReplyPayload,
		canAnswer: canAnswer,
		fileRowHtml: fileRowHtml,
		linkRowHtml: linkRowHtml,
		assetsHtml: assetsHtml,
		assetsBodyHtml: assetsBodyHtml,
		seeAllHtml: seeAllHtml,
		byDay: byDay,
		dayLabel: dayLabel,
		monthLabel: monthLabel,
		prettyUrl: prettyUrl,
		sizeText: sizeText,
		PREVIEW: PREVIEW,
		ASSET_PER_PAGE: ASSET_PER_PAGE,
	};
	if (typeof window !== 'undefined') window.NaotaTeams = publicApi;
	if (typeof module !== 'undefined' && module.exports) module.exports = publicApi;
})();
