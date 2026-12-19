/* The six shared reactions, used by the Team chat (teams.js) and the private chat
   (chat-reactions.js, driven from app.js).

   Contract: team-chat-t2-contract sections 1, 2, 3 and 6. This is the only file in the repo that
   holds the six emoji; test_icons.py allows them here, inside the EMOJI table, and nowhere else.

   - Removing a reaction sends `value: "none"`. The screen shows emoji only (a Zalo style like
     button in the bubble corner, see cornerHtml). Reasons, the speak/silent axis and comments are
     still accepted by the route, but the UI always sends them empty.
   - `status` is written by the host; the UI only shows its i18n label and the host's own
     `status_reason` sentence.
   - Duplicate guard: every action carries a `nonce` until it gets an answer. A network error or a
     5xx resends with the same nonce; a success or a 4xx means the next action gets a fresh one
     (see nonceKeeper).

   The *Html builders, nextReaction, payload and nonceKeeper touch neither the DOM nor the network,
   so the node tests can call them. `opts.prefix` picks the class family: "tm" on the Team page
   (its markup is unchanged), "jr" (the default) in the private chat. */
(function () {
	'use strict';

	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = String(require('./i18n/vi.json')[key] || key);
			return text.replace(/\{(\w+)\}/g, function (whole, name) {
				var given = vars ? vars[name] : null;
				return given == null ? whole : String(given);
			});
		} catch (err) {
			return key;
		}
	}

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	// The six reactions of team-chat-design 14.1. The values stay as they were so stored
	// reactions still resolve. The emoji are product data (what the owner picked), not decoration.
	var EMOJI = [
		{ value: 'like', emoji: '👍', key: 'teams.react.like' },
		{ value: 'love', emoji: '❤️', key: 'teams.react.love' },
		{ value: 'haha', emoji: '😂', key: 'teams.react.haha' },
		{ value: 'wow', emoji: '😮', key: 'teams.react.wow' },
		{ value: 'sad', emoji: '😢', key: 'teams.react.sad' },
		{ value: 'angry', emoji: '😡', key: 'teams.react.angry' },
	];
	// Every i18n key is spelled out in full so the i18n checker can see which ones are used.
	var REASONS = [
		{ value: 'on_point', key: 'teams.reason.on_point' },
		{ value: 'wrong_facts', key: 'teams.reason.wrong_facts' },
		{ value: 'missing', key: 'teams.reason.missing' },
		{ value: 'too_long', key: 'teams.reason.too_long' },
		{ value: 'unclear', key: 'teams.reason.unclear' },
		{ value: 'off_topic', key: 'teams.reason.off_topic' },
	];
	// Speak/silent axis (spec 8.4): pick at most one, separate from the quality reasons; "" = none.
	var AXES = [
		{ value: 'should_speak', key: 'react.axis.should_speak' },
		{ value: 'should_silent', key: 'react.axis.should_silent' },
	];
	var STATUS_KEY = {
		received: 'react.status.received',
		pending_review: 'react.status.pending_review',
		reviewing: 'react.status.reviewing',
		adjusted: 'react.status.adjusted',
		no_change: 'react.status.no_change',
		waiting_quota: 'react.status.waiting_quota',
		stored_only: 'react.status.stored_only',
	};
	var COMMENT_MAX = 500;
	var LONG_PRESS_MS = 500;
	// A finger that drifts further than this while holding cancels the long press.
	var DRIFT_PX = 10;
	var RELEASE_EVENTS = ['pointerup', 'pointercancel', 'pointerleave'];

	function entryFor(table, value) {
		var hit = null;
		table.some(function (entry) {
			if (entry.value !== value) return false;
			hit = entry;
			return true;
		});
		return hit;
	}

	function emojiOf(value) {
		return entryFor(EMOJI, value);
	}

	// Picking the emoji already chosen clears it; picking another one switches (spec 14.1).
	function nextReaction(cur, pick) {
		if (cur === pick) return 'none';
		return pick;
	}

	function classPrefix(opts) {
		return (opts && opts.prefix) || 'jr';
	}

	function activeValue(R) {
		if (!R || !R.value || R.value === 'none') return '';
		return R.value;
	}

	// Body for the reaction route, nonce not included yet. Unknown values are dropped here so the
	// duplicate-guard signature of the same action never changes.
	function payload(value, reasons, axis, comment, seenSha) {
		var chosen = [];
		(reasons || []).forEach(function (reason) {
			var known = entryFor(REASONS, reason) !== null;
			if (known && chosen.indexOf(reason) === -1) chosen.push(reason);
		});
		var body = {
			value: value && emojiOf(value) ? value : 'none',
			reasons: chosen,
			axis: entryFor(AXES, axis) ? axis : '',
			comment: String(comment || '')
				.trim()
				.slice(0, COMMENT_MAX),
		};
		if (seenSha) body.seen_sha = String(seenSha);
		return body;
	}

	function newNonce() {
		try {
			var hasUuid = typeof crypto !== 'undefined' && crypto.randomUUID;
			if (hasUuid) return crypto.randomUUID();
		} catch (err) {
			// Older browsers: use the time-and-random fallback below.
		}
		var stamp = Date.now().toString(36);
		var noise = Math.random().toString(36).slice(2, 12);
		return 'r' + stamp + noise;
	}

	// One nonce per action. take(key, body) hands back the open nonce when the same message is
	// sent with the same body again (a retry after a network error); a different body is a new
	// action with a new nonce. settle(key, code) keeps the nonce for a retry when code is 0
	// (network) or 5xx, and drops it after a 2xx or 4xx.
	function nonceKeeper(gen) {
		var open = {};
		var mint = gen || newNonce;
		function take(key, body) {
			var signature = JSON.stringify(body || {});
			var held = open[key];
			if (held && held.sig === signature) return held.nonce;
			var fresh = { sig: signature, nonce: mint() };
			open[key] = fresh;
			return fresh.nonce;
		}
		function settle(key, code) {
			var status = Number(code) || 0;
			var retryable = status === 0 || status >= 500;
			if (!retryable) delete open[key];
		}
		function has(key) {
			return Boolean(open[key]);
		}
		return { take: take, settle: settle, has: has };
	}

	// Both chats react with plain emoji, Zalo style. Reasons, the speak/silent axis, the comment
	// box and the host status label no longer appear on screen (the route still takes them, the
	// UI sends them empty). To correct an answer the owner simply replies to it.

	function pickButton(prefix, mid, entry, cur) {
		var label = esc(tw(entry.key));
		var attrs = [
			'type="button"',
			'class="' + prefix + '-rx-pick"',
			'data-react="' + entry.value + '"',
			'data-mid="' + mid + '"',
			'aria-pressed="' + String(cur === entry.value) + '"',
			'aria-label="' + label + '"',
			'title="' + label + '"',
		];
		return '<button ' + attrs.join(' ') + '>' + entry.emoji + '</button>';
	}

	// The six emoji in one floating pill. opts: prefix.
	function barHtml(mid, cur, opts) {
		var prefix = classPrefix(opts);
		var safeMid = esc(mid);
		var buttons = EMOJI.map(function (entry) {
			return pickButton(prefix, safeMid, entry, cur);
		});
		var open =
			'<div class="' +
			prefix +
			'-rx-bar" role="toolbar" aria-label="' +
			esc(tw('teams.react')) +
			'">';
		return open + buttons.join('') + '</div>';
	}

	// The reaction corner under an answer bubble, bottom right like Zalo: the chosen emoji or an
	// outline thumbs-up. Pressing it likes (or clears the current reaction); hovering, or a long
	// press on a phone, shows the six emoji. opts: prefix, last (newest answer keeps the button
	// visible), open (pill shown without hover), icon (html of the outline thumbs-up).
	function cornerHtml(mid, R, opts) {
		opts = opts || {};
		var prefix = classPrefix(opts);
		var cur = activeValue(R);
		var entry = cur ? emojiOf(cur) : null;
		var likeText = tw('teams.react.like');
		var aria = entry ? tw('teams.react_remove', { what: tw(entry.key) }) : likeText;
		var classes = [prefix + '-rx'];
		if (entry) classes.push('has');
		if (opts.last) classes.push('is-last');
		if (opts.open) classes.push('is-open');
		var face = entry
			? '<span class="' + prefix + '-rx-emoji">' + entry.emoji + '</span>'
			: opts.icon || '';
		var toggle =
			'<button type="button" class="' +
			prefix +
			'-rx-btn" data-rx-toggle="' +
			esc(mid) +
			'" aria-label="' +
			esc(aria) +
			'" title="' +
			esc(entry ? tw(entry.key) : likeText) +
			'">' +
			face +
			'</button>';
		return '<div class="' + classes.join(' ') + '">' + toggle + barHtml(mid, cur, opts) + '</div>';
	}

	// What a press on the corner sends: "like" on an empty corner, "none" when one is set.
	function cornerToggle(R) {
		return activeValue(R) ? 'none' : 'like';
	}

	function hasSomething(agent) {
		if (!agent) return false;
		return Boolean(emojiOf(agent.value) || (agent.reasons || []).length || agent.comment);
	}

	// Most used emoji first (ties keep first-seen order), at most three.
	function topEmoji(rows) {
		var tally = {};
		var seen = [];
		rows.forEach(function (agent) {
			var entry = emojiOf(agent.value);
			if (!entry) return;
			if (tally[entry.value] === undefined) {
				tally[entry.value] = 0;
				seen.push(entry);
			}
			tally[entry.value] += 1;
		});
		return seen
			.slice()
			.sort(function (a, b) {
				return tally[b.value] - tally[a.value];
			})
			.slice(0, 3);
	}

	function agentNotes(agent) {
		var notes = [];
		(agent.reasons || []).forEach(function (reason) {
			var entry = entryFor(REASONS, reason);
			if (entry) notes.push(tw(entry.key));
		});
		if (agent.comment) notes.push(String(agent.comment).slice(0, COMMENT_MAX));
		return notes;
	}

	function emojiSpan(prefix, entry) {
		return '<span class="' + prefix + '-react-emoji">' + entry.emoji + '</span>';
	}

	// Read-only reactions of the leader and members (contract 5), shown the Zalo way: one small
	// pill on the bubble edge with the emoji used (top three) and how many reacted, instead of an
	// "emoji + name" chip per assistant. Hovering, or tapping on a phone (the pill takes focus),
	// opens a plain card with one row per assistant: its emoji, then its name.
	function agentChipsHtml(list, opts) {
		var prefix = classPrefix(opts);
		var rows = (list || []).filter(hasSomething);
		if (rows.length === 0) return '';
		var spoken = [];
		var card = '';
		rows.forEach(function (agent) {
			var entry = emojiOf(agent.value);
			var name = agent.name || agent.agent_key || '?';
			var notes = agentNotes(agent);
			var said = (entry ? [tw(entry.key)] : []).concat(notes);
			spoken.push(tw('react.agent_chip', { name: name, what: said.join(', ') }));
			var note = notes.length
				? '<span class="' + prefix + '-react-note">' + esc(notes.join(', ')) + '</span>'
				: '';
			card +=
				'<span class="' +
				prefix +
				'-react-row">' +
				(entry ? emojiSpan(prefix, entry) : '') +
				'<span class="' +
				prefix +
				'-react-name">' +
				esc(name) +
				note +
				'</span></span>';
		});
		var pillFaces = topEmoji(rows)
			.map(function (entry) {
				return emojiSpan(prefix, entry);
			})
			.join('');
		// The pill and the card are hidden from screen readers, which read the hidden text instead
		// (an aria-label on a bare span is not always announced), so nothing is read twice.
		var pill =
			'<span class="' +
			prefix +
			'-react-pill" aria-hidden="true">' +
			pillFaces +
			'<span class="' +
			prefix +
			'-react-n">' +
			rows.length +
			'</span></span>';
		var who = '<span class="' + prefix + '-react-who" aria-hidden="true">' + card + '</span>';
		var spokenText = '<span class="' + prefix + '-react-sr">' + esc(spoken.join('; ')) + '</span>';
		return (
			'<div class="' +
			prefix +
			'-react-agents"><span class="' +
			prefix +
			'-react-agent" tabindex="0">' +
			pill +
			who +
			spokenText +
			'</span></div>'
		);
	}

	// Long press of LONG_PRESS_MS on touch screens only (a mouse keeps its normal text selection).
	// Moving more than DRIFT_PX cancels it. When a hold did open the pill, the touch context menu
	// of that same hold is suppressed. Returns a function that removes the listeners.
	function bindLongPress(root, selector, onOpen) {
		if (!root || !root.addEventListener) return function () {};
		var timer = null;
		var startX = 0;
		var startY = 0;
		var opened = false;
		function cancel() {
			clearTimeout(timer);
			timer = null;
		}
		function onDown(e) {
			// iOS fires no contextmenu after a hold, so clear the flag on every new touch or it
			// would swallow the menu of a later one.
			opened = false;
			if (e.pointerType === 'mouse') return;
			var target = e.target;
			var host = target && target.closest && target.closest(selector);
			if (!host || target.closest('button, a, input, textarea, select, label')) return;
			cancel();
			startX = e.clientX;
			startY = e.clientY;
			timer = setTimeout(function () {
				timer = null;
				opened = true;
				onOpen(host, e);
			}, LONG_PRESS_MS);
		}
		function onMove(e) {
			if (!timer) return;
			var drifted =
				Math.abs(e.clientX - startX) > DRIFT_PX || Math.abs(e.clientY - startY) > DRIFT_PX;
			if (drifted) cancel();
		}
		function onMenu(e) {
			if (!opened) return;
			e.preventDefault();
			opened = false;
		}
		var wiring = [
			['pointerdown', onDown],
			['pointermove', onMove],
			['contextmenu', onMenu],
		].concat(
			RELEASE_EVENTS.map(function (name) {
				return [name, cancel];
			}),
		);
		wiring.forEach(function (pair) {
			root.addEventListener(pair[0], pair[1]);
		});
		return function unbind() {
			cancel();
			wiring.forEach(function (pair) {
				root.removeEventListener(pair[0], pair[1]);
			});
		};
	}

	var api = {
		EMOJI: EMOJI,
		REASONS: REASONS,
		AXES: AXES,
		STATUS_KEY: STATUS_KEY,
		COMMENT_MAX: COMMENT_MAX,
		LONG_PRESS_MS: LONG_PRESS_MS,
		emojiOf: emojiOf,
		nextReaction: nextReaction,
		payload: payload,
		newNonce: newNonce,
		nonceKeeper: nonceKeeper,
		agentChipsHtml: agentChipsHtml,
		barHtml: barHtml,
		cornerHtml: cornerHtml,
		cornerToggle: cornerToggle,
		bindLongPress: bindLongPress,
		esc: esc,
	};
	if (typeof window !== 'undefined') window.NaotaReactions = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
