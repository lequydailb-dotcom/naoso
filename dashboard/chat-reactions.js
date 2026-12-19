/* The six reactions on answers in a private chat (the main Chat page and the Partners page), T2.

   Contract: team-chat-t2-contract sections 4 and 6. The emoji table, chips, picker and state all come
   from reactions.js; this file only wires them onto the answer bubbles of #chatArea (called by app.js):

   - attach(el, info): a bubble that already has a message id (history: `m.id`) gets `data-mid`,
     `data-sid` and the reaction row. No id means no button (nothing to react to on an unsaved message).
   - expect(sid, el, entry): the bubble a turn just finalised waits for the `turn_saved` frame to learn
     its message id (if the frame came FIRST, they are paired at once).
   - onFrame(data, hint): WS frames `turn_saved` (gives the id to the bubble just finalised, or keeps it
     until that bubble exists) and `chat_reaction` (redraws every bubble of that message in the pane,
     including changes made in another tab). turnDone(sid) closes a turn.
   - refresh(sid, items): after F5 and on socket reconnect, asks again for the reactions of the shown
     messages and fills in missing ids.

   Sending: POST /sessions/{sid}/messages/{mid}/reaction?brain=..., with a nonce kept per action
   (reactions.js nonceKeeper), so Retry after a network drop resends the same nonce. No model call, no
   turn. Only answer bubbles (role assistant) get a row.

   rowHtml and reactionUrl are pure (no DOM, no network) so tests can run them under node. */
(function () {
	'use strict';

	var shared =
		(typeof window !== 'undefined' && window.NaotaReactions) || require('./reactions.js');

	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}
	var esc = shared.esc;

	function icon(name, opts) {
		return typeof window !== 'undefined' && window.ic ? window.ic(name, opts) : '';
	}

	function reactionUrl(sid, mid, brain) {
		var path = '/sessions/' + encodeURIComponent(sid) + '/messages/' + encodeURIComponent(mid);
		return path + '/reaction?brain=' + encodeURIComponent(brain || 'brain');
	}

	function errorLineHtml(error, mid) {
		if (!error) return '';
		var retry = error.retry
			? '<button type="button" class="ws-btn" data-react-retry="' +
				mid +
				'">' +
				esc(tw('react.retry')) +
				'</button>'
			: '';
		return (
			'<div class="jr-react-err" role="alert"><span>' +
			esc(error.text) +
			'</span>' +
			retry +
			'</div>'
		);
	}

	// The reaction corner of one answer (Zalo style). A zero-height anchor placed right after the
	// bubble pins the corner to the bubble's bottom right: the chosen emoji, or an outline thumbs-up.
	// Pressing it likes (or removes the reaction); hovering it, or a long press on a phone, shows
	// the six emoji. Below it sits an error line with Retry.
	// st: {mid, reaction, open, busy, error: {text, retry}}
	function rowHtml(state) {
		var mid = esc(state.mid);
		var errorLine = errorLineHtml(state.error, mid);
		var corner = shared.cornerHtml(state.mid, state.reaction, {
			prefix: 'jr',
			open: Boolean(state.open),
			icon: icon('thumbs-up'),
		});
		var cls = 'jr-chat' + (state.busy ? ' is-busy' : '');
		return (
			'<div class="' +
			cls +
			'" data-jr-mid="' +
			mid +
			'"><div class="jr-anchor">' +
			corner +
			'</div>' +
			errorLine +
			'</div>'
		);
	}

	var paneRoot = null;
	var settings = {};
	var nonces = shared.nonceKeeper();
	// Frames do not arrive in a fixed order: a normal turn sends `response` and then `turn_saved`,
	// while the voice lane and workflow chat save FIRST (turn_saved before response). Both sides are
	// kept and whichever comes second pairs them:
	//   pending[sid]: a finalised bubble waiting for its id; early[sid]: an id that came before its bubble.
	// Each entry has `at` and `doneAt` (when that turn's turn_done came): more than GRACE_MS after
	// turn_done it belongs to an old turn and is dropped.
	var awaitingId = {};
	var earlyIds = {};
	var AFTER_DONE_MS = 3000;
	var EARLY_TTL_MS = 60000;
	var WAIT_TTL_MS = 120000;
	// The latest authoritative write per message (a finished POST, a chat_reaction frame). A
	// refresh() that started BEFORE that write throws its result away.
	var writeCount = 0;
	var lastWriteAt = {};

	function now() {
		return Date.now();
	}

	function live(item, maxAge) {
		if (!item) return false;
		var at = now();
		if (!(at - item.at < maxAge)) return false;
		return !item.doneAt || at - item.doneAt < AFTER_DONE_MS;
	}

	function keyOf(sid, mid) {
		return String(sid) + '|' + String(mid);
	}

	function midValue(raw) {
		return /^\d+$/.test(String(raw)) ? Number(raw) : raw;
	}

	function notifyChange() {
		try {
			if (settings.onChange) settings.onChange();
		} catch (e) {}
	}

	function brainFor(state) {
		if (state.brain) return state.brain;
		try {
			return (settings.brain && settings.brain()) || 'brain';
		} catch (e) {
			return 'brain';
		}
	}

	function firstBubble(msgEl) {
		for (var child = msgEl.firstElementChild; child; child = child.nextElementSibling) {
			if (child.classList.contains('bubble')) return child;
		}
		return null;
	}

	// Right after the bubble, so the row sits on the bubble's bottom edge (not under the small buttons).
	function placeAfterBubble(msgEl, node) {
		var bubble = firstBubble(msgEl);
		if (bubble) msgEl.insertBefore(node, bubble.nextSibling);
		else msgEl.appendChild(node);
	}

	function htmlNode(html) {
		var holder = document.createElement('div');
		holder.innerHTML = html;
		return holder.firstChild;
	}

	function drawRow(msgEl) {
		var state = msgEl && msgEl._jr;
		if (!state) return;
		var previous = msgEl.querySelector('.jr-chat');
		var node = htmlNode(rowHtml(state));
		if (previous) previous.parentNode.replaceChild(node, previous);
		else placeAfterBubble(msgEl, node);
	}

	function attach(msgEl, details) {
		if (!msgEl || !details || details.mid == null || details.mid === '' || !details.sid)
			return false;
		msgEl.dataset.mid = String(details.mid);
		msgEl.dataset.sid = String(details.sid);
		if (details.sha) msgEl.dataset.sha = String(details.sha);
		msgEl._jr = {
			sid: String(details.sid),
			mid: String(details.mid),
			sha: details.sha || '',
			brain: details.brain || '',
			reaction: details.reaction || null,
			entry: details.entry || null,
			open: false,
			busy: false,
			error: null,
		};
		drawRow(msgEl);
		return true;
	}

	// Give a just-finalised bubble its message id (a new message has no reaction yet) and write it
	// into the kept conversation too, so the button survives F5.
	function giveId(msgEl, sid, mid, sha, entry) {
		if (entry) {
			entry.mid = mid;
			entry.sha = sha || '';
			entry.reaction = null;
		}
		attach(msgEl, { sid: sid, mid: mid, sha: sha || '', reaction: null, entry: entry || null });
		notifyChange();
	}

	function expect(sid, msgEl, entry) {
		if (!sid || !msgEl) return;
		// A turn with two response frames (rewritten after NAOTA_LESSON is stripped): when the bubble
		// already has an id, only copy that id into the kept conversation.
		if (msgEl.dataset.mid) {
			if (entry && entry.mid == null && msgEl._jr) {
				entry.mid = midValue(msgEl._jr.mid);
				entry.sha = msgEl._jr.sha || '';
				notifyChange();
			}
			return;
		}
		var arrived = earlyIds[sid];
		delete earlyIds[sid];
		if (live(arrived, EARLY_TTL_MS)) {
			delete awaitingId[sid];
			giveId(msgEl, sid, arrived.mid, arrived.sha, entry);
			return;
		}
		awaitingId[sid] = { el: msgEl, entry: entry || null, at: now() };
	}

	// turn_done of a session: a waiting entry lives only GRACE_MS longer (turn_saved may land at the
	// same moment); after that it belongs to an old turn.
	function turnDone(sid) {
		[awaitingId[sid], earlyIds[sid]].forEach(function (item) {
			if (item && !item.doneAt) item.doneAt = now();
		});
	}

	function quoteless(value) {
		return String(value).replace(/"/g, '');
	}

	function answerBubbles(sid, mid) {
		if (!paneRoot) return [];
		var found = paneRoot.querySelectorAll('.msg-naota[data-mid="' + quoteless(mid) + '"]');
		return Array.prototype.filter.call(found, function (msgEl) {
			return msgEl._jr && msgEl._jr.sid === String(sid);
		});
	}

	// Write the reaction to every bubble of the message (one tab may show the same message twice).
	// With `since` (a refresh() result) it is skipped when the message had a newer authoritative
	// write after that refresh began.
	function apply(sid, mid, given, quiet, since) {
		var key = keyOf(sid, mid);
		if (since == null) lastWriteAt[key] = ++writeCount;
		else if ((lastWriteAt[key] || 0) > since) return 0;
		var targets = answerBubbles(sid, mid);
		targets.forEach(function (msgEl) {
			var state = msgEl._jr;
			state.reaction = given || null;
			// The host just confirmed: any old error line is no longer true.
			if (since == null) state.error = null;
			if (state.entry) state.entry.reaction = given || null;
			drawRow(msgEl);
		});
		if (targets.length && !quiet) notifyChange();
		return targets.length;
	}

	// ── The chat's assistant reacting to the owner's message: read-only chips under that bubble ──
	// The same chips as the Team chat (reactions.js agentChipsHtml). `agentRowHtml` is pure for node tests.
	function agentRowHtml(list) {
		var chips = shared.agentChipsHtml(list || [], { prefix: 'jr' });
		if (!chips) return '';
		return '<div class="jr-user-agents">' + chips + '</div>';
	}

	// Draw (or redraw) the chips on one owner bubble and remember the message id on it.
	function markUser(msgEl, details) {
		if (!msgEl || !details) return false;
		if (details.mid != null && details.mid !== '') msgEl.dataset.mid = String(details.mid);
		if (details.sid) msgEl.dataset.sid = String(details.sid);
		msgEl._jra = details.list || [];
		var previous = msgEl.querySelector('.jr-user-agents');
		var html = agentRowHtml(msgEl._jra);
		if (!html) {
			if (previous) previous.parentNode.removeChild(previous);
			return false;
		}
		var node = htmlNode(html);
		if (previous) previous.parentNode.replaceChild(node, previous);
		else placeAfterBubble(msgEl, node);
		return true;
	}

	function hasClass(node, name) {
		return Boolean(node.classList) && node.classList.contains(name);
	}

	// A voice draft (.msg-nhap-giong: spoken while a turn runs, not sent yet) is never the message
	// that was reacted to.
	function isVoiceDraft(node) {
		return hasClass(node, 'msg-nhap-giong');
	}

	// Walk back from the answer to the owner bubble of the same turn.
	function ownerBefore(answer, mid) {
		for (var prev = answer.previousElementSibling; prev; prev = prev.previousElementSibling) {
			if (isVoiceDraft(prev)) continue;
			if (hasClass(prev, 'msg-user')) {
				var otherId = prev.dataset.mid && prev.dataset.mid !== String(mid);
				return otherId ? null : prev;
			}
			if (hasClass(prev, 'msg-naota') && prev.dataset.mid) return null;
		}
		return null;
	}

	// The owner bubble a `chat_agent_reaction` frame is about: by its id, else the owner bubble right
	// before the answer (`answer_id`) of the same turn, else (an emoji with no words) the last owner
	// bubble of the open chat.
	function userBubbleFor(sid, mid, answerId, isOpen) {
		if (!paneRoot) return null;
		var exact = paneRoot.querySelector(
			'.msg-user[data-mid="' + quoteless(mid) + '"][data-sid="' + quoteless(sid) + '"]',
		);
		if (exact) return exact;
		var answer = answerId ? answerBubbles(sid, answerId)[0] : null;
		if (answer) return ownerBefore(answer, mid);
		if (!isOpen) return null;
		var owners = Array.prototype.filter.call(
			paneRoot.querySelectorAll('.msg-user'),
			function (node) {
				return !isVoiceDraft(node);
			},
		);
		var last = owners[owners.length - 1] || null;
		if (!last) return null;
		return !last.dataset.mid || last.dataset.mid === String(mid) ? last : null;
	}

	// `entryFor(mid, answerId)` (app.js): the kept copy of that owner message, so a reload draws the
	// chips again.
	function onAgentFrame(data, opts) {
		if (!data || data.type !== 'chat_agent_reaction' || data.message_id == null) return false;
		var options = opts || {};
		var msgEl = userBubbleFor(data.session_id, data.message_id, data.answer_id, !!options.isOpen);
		var list = data.agent_reactions || [];
		var entry = null;
		try {
			if (options.entryFor) entry = options.entryFor(data.message_id, data.answer_id);
		} catch (e) {
			entry = null;
		}
		if (entry) {
			entry.mid = midValue(data.message_id);
			entry.agentReactions = list;
		}
		var drawn = msgEl
			? markUser(msgEl, { sid: data.session_id, mid: data.message_id, list: list })
			: false;
		if (entry || drawn) notifyChange();
		return drawn;
	}

	function onTurnSaved(data, hint) {
		var sid = data.session_id;
		if (!sid || data.message_id == null) return false;
		var waiting = awaitingId[sid];
		delete awaitingId[sid];
		var sha = data.content_sha || '';
		// The waiting bubble, if still valid and without an id; else the turn's streaming bubble
		// (a hint from app.js).
		if (live(waiting, WAIT_TTL_MS) && waiting.el && !waiting.el.dataset.mid) {
			giveId(waiting.el, sid, data.message_id, sha, waiting.entry);
			return true;
		}
		var streaming = hint && hint.bubble;
		if (streaming && !streaming.dataset.mid) {
			giveId(streaming, sid, data.message_id, sha, null);
			return true;
		}
		// No bubble yet (voice lane, workflow chat saving before the response): keep the id for expect().
		earlyIds[sid] = { mid: data.message_id, sha: sha, at: now() };
		return false;
	}

	function onFrame(data, hint) {
		if (!data) return false;
		switch (data.type) {
			case 'turn_saved':
				return onTurnSaved(data, hint);
			case 'chat_reaction':
				return apply(data.session_id, data.message_id, data.reaction || null) > 0;
			case 'chat_agent_reaction':
				return onAgentFrame(data, hint);
			default:
				return false;
		}
	}

	function stateOf(target) {
		var box = target && target.closest && target.closest('.jr-chat');
		var msgEl = box && box.closest('.msg-naota');
		return msgEl && msgEl._jr ? msgEl : null;
	}

	function focusCorner(msgEl) {
		var btn = msgEl.querySelector('.jr-rx-btn');
		if (!btn) return;
		try {
			btn.focus();
		} catch (e) {}
	}

	var pillOwner = null; // the answer whose six-emoji pill a long press opened (phones)

	function setPillOpen(msgEl, open) {
		if (pillOwner && pillOwner !== msgEl && pillOwner._jr) {
			pillOwner._jr.open = false;
			drawRow(pillOwner);
		}
		msgEl._jr.open = open;
		pillOwner = open ? msgEl : null;
		drawRow(msgEl);
		var first = open ? msgEl.querySelector('.jr-rx-pick') : null;
		if (!first) return;
		try {
			first.focus({ preventScroll: true });
		} catch (e) {}
	}

	function failureFor(code, reply) {
		if (code === 0) return { text: tw('react.err_network'), retry: true };
		return { text: tw('react.err', { e: (reply && reply.error) || code }), retry: code >= 500 };
	}

	// Hearting or liking an answer is the best moment to ask for a GitHub star (star-nudge.js).
	function announcePositive(reaction) {
		var kind = (reaction || {}).value;
		if (kind === 'love' || kind === 'like') {
			try {
				window.dispatchEvent(new CustomEvent('naota:react-positive', { detail: { value: kind } }));
			} catch (e) {}
		}
	}

	function postReaction(msgEl, value) {
		var state = msgEl._jr;
		var body = shared.payload(value, [], '', '', state.sha);
		var key = keyOf(state.sid, state.mid);
		body.nonce = nonces.take(key, body);
		state.last = { value: value };
		state.busy = true;
		state.error = null;
		drawRow(msgEl);
		function finish(code, reply) {
			nonces.settle(key, code);
			state.busy = false;
			if (!(code === 200 && reply && reply.ok !== false)) {
				state.error = failureFor(code, reply);
				drawRow(msgEl);
				return;
			}
			state.open = false;
			if (pillOwner === msgEl) pillOwner = null;
			var confirmed = reply.reaction || null;
			if (!apply(state.sid, state.mid, confirmed)) {
				state.reaction = confirmed;
				drawRow(msgEl);
			}
			announcePositive(reply.reaction);
		}
		var request = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body),
		};
		return fetch(reactionUrl(state.sid, state.mid, brainFor(state)), request).then(
			function (res) {
				return res
					.json()
					.catch(function () {
						return {};
					})
					.then(function (reply) {
						finish(res.status, reply || {});
					});
			},
			function () {
				finish(0, null);
			},
		);
	}

	function handleClick(e) {
		var target = e.target;
		// A press anywhere else closes the pill a long press opened.
		if (
			pillOwner &&
			pillOwner._jr &&
			pillOwner.contains &&
			!(target && pillOwner.contains(target))
		) {
			pillOwner._jr.open = false;
			drawRow(pillOwner);
			pillOwner = null;
		}
		var hit =
			target &&
			target.closest &&
			target.closest('[data-rx-toggle],[data-react],[data-react-retry]');
		var msgEl = hit && stateOf(hit);
		if (!msgEl || msgEl._jr.busy) return;
		var state = msgEl._jr;
		var flags = hit.dataset;
		if (flags.reactRetry != null)
			return state.last ? postReaction(msgEl, state.last.value) : undefined;
		if (flags.rxToggle != null) return postReaction(msgEl, shared.cornerToggle(state.reaction));
		if (flags.react != null) {
			return postReaction(msgEl, shared.nextReaction((state.reaction || {}).value, flags.react));
		}
	}

	// Esc closes the pill and STOPS there: the page's own Esc (app.js) would also turn off the
	// speaker and hands-free mode.
	function handleKey(e) {
		if (e.key !== 'Escape') return;
		var msgEl = stateOf(e.target);
		if (!msgEl || !msgEl._jr.open) return;
		e.preventDefault();
		e.stopPropagation();
		setPillOpen(msgEl, false);
		focusCorner(msgEl);
	}

	function norm(text) {
		return String(text || '')
			.replace(/<!--[\s\S]*?-->/g, '')
			.replace(/\s+/g, ' ')
			.trim();
	}

	// Index just before the server message with id, or `fallback` when none has it.
	function slotBefore(msgs, id, fallback) {
		for (var k = msgs.length - 1; k >= 0; k--) {
			if (String(msgs[k].id) === String(id)) return k - 1;
		}
		return fallback;
	}

	// Bubbles restored from the local copy without an id (saved by an old build, or a missed
	// turn_saved) are paired with the server's answers from the bottom up. A message with an id is an
	// anchor; one without is matched by content (hidden blocks removed, whitespace collapsed), at most
	// two messages off. No match: the bubble stays without a button (never another message's id).
	function backfill(sid, items, msgs) {
		var bound = 0;
		var cursor = msgs.length - 1;
		for (var i = items.length - 1; i >= 0 && cursor >= 0; i--) {
			var item = items[i] || {};
			var entry = item.entry || null;
			if (entry && entry.mid != null) {
				cursor = slotBefore(msgs, entry.mid, cursor);
				continue;
			}
			var wanted = norm(entry && entry.text);
			if (!wanted || !item.el || item.el.dataset.mid) continue;
			var found = -1;
			for (var k = cursor; k >= 0 && k >= cursor - 2 && found < 0; k--) {
				if (norm(msgs[k].content) === wanted) found = k;
			}
			if (found < 0) continue;
			var msg = msgs[found];
			cursor = found - 1;
			if (answerBubbles(sid, msg.id).length) continue;
			var sha = msg.content_sha || '';
			var reaction = msg.reaction || null;
			if (entry) {
				entry.mid = msg.id;
				entry.sha = sha;
				entry.reaction = reaction;
			}
			attach(item.el, { sid: sid, mid: msg.id, sha: sha, reaction: reaction, entry: entry });
			bound++;
		}
		return bound;
	}

	// After F5 (and on socket reconnect) the pane is rebuilt from the local copy, while reactions may
	// have changed on another device or during the outage. Ask for as many messages as are shown (at
	// most 200), correct reactions from the server and give ids to bubbles still missing one.
	// items: [{el, entry}] the restored answers in order (optional; without it only bubbles that
	// already have an id are corrected).
	function refresh(sid, items) {
		if (!paneRoot || !sid || typeof fetch !== 'function') return Promise.resolve(0);
		var shown = items
			? items.length
			: paneRoot.querySelectorAll('.msg-naota[data-mid][data-sid="' + quoteless(sid) + '"]').length;
		if (!shown) return Promise.resolve(0);
		var limit = Math.min(200, shown * 2 + 10);
		var since = writeCount;
		var url = '/sessions/' + encodeURIComponent(sid) + '/messages?limit=' + limit;
		return fetch(url, { credentials: 'same-origin' })
			.then(function (res) {
				return res.json();
			})
			.then(function (payload) {
				var answers = ((payload && payload.messages) || []).filter(function (m) {
					return m.role === 'assistant' && m.id != null;
				});
				var touched = items ? backfill(sid, items, answers) : 0;
				answers.forEach(function (m) {
					if ('reaction' in m) touched += apply(sid, m.id, m.reaction || null, true, since);
				});
				if (touched) notifyChange();
				return touched;
			})
			.catch(function () {
				return 0;
			});
	}

	function redrawAll() {
		if (!paneRoot) return;
		Array.prototype.forEach.call(paneRoot.querySelectorAll('.msg-naota[data-mid]'), drawRow);
	}

	function bindPress(pressKit) {
		// Phone: holding the reaction corner opens the msg-press.js emoji row (slide to pick). Holding
		// the message itself is the phone's own text selection and Copy (the dimmed Reply / Copy card
		// got in the way of copying); Reply, Copy, Edit and Send again are in the row a tap on the
		// message shows (.acts-on).
		pressKit.bind(paneRoot, {
			selector: '.msg-naota, .msg-user',
			bubble: '.bubble',
			holdOn: '.jr-rx-btn',
			holdOnly: true,
			emoji: shared.EMOJI,
			canReact: function (msgEl) {
				return !!(msgEl._jr && msgEl.classList.contains('msg-naota'));
			},
			current: function (msgEl) {
				return msgEl._jr && msgEl._jr.reaction ? msgEl._jr.reaction.value : '';
			},
			react: function (msgEl, value) {
				if (!msgEl._jr || msgEl._jr.busy) return;
				postReaction(msgEl, shared.nextReaction((msgEl._jr.reaction || {}).value, value));
			},
		});
	}

	function quoteButton(msgEl) {
		return msgEl.querySelector('.msg-act[data-act="quote"]');
	}

	function bindSwipe(swipeKit) {
		// Phone: swiping a message to the left quotes it, like Zalo. It presses the message's own
		// Quote button, so the quote is exactly what that button takes (the whole message, Naota's
		// original markdown).
		swipeKit.bind(paneRoot, {
			selector: '.msg-naota, .msg-user',
			bubble: '.bubble',
			can: function (msgEl) {
				return !!quoteButton(msgEl);
			},
			run: function (msgEl) {
				var btn = quoteButton(msgEl);
				if (btn) btn.click();
			},
		});
	}

	function init(opts) {
		settings = opts || {};
		if (paneRoot || !settings.root) return;
		paneRoot = settings.root;
		paneRoot.addEventListener('click', handleClick);
		paneRoot.addEventListener('keydown', handleKey);
		var inBrowser = typeof window !== 'undefined';
		if (inBrowser && window.NaotaMsgPress) bindPress(window.NaotaMsgPress);
		if (inBrowser && window.NaotaMsgSwipe) bindSwipe(window.NaotaMsgSwipe);
		// A UI language change redraws the labels of every reaction row.
		if (inBrowser && window.addEventListener) window.addEventListener('naota:i18n', redrawAll);
	}

	var api = {
		init: init,
		attach: attach,
		expect: expect,
		turnDone: turnDone,
		onFrame: onFrame,
		apply: apply,
		refresh: refresh,
		rowHtml: rowHtml,
		reactionUrl: reactionUrl,
		norm: norm,
		agentRowHtml: agentRowHtml,
		markUser: markUser,
		onAgentFrame: onAgentFrame,
	};
	if (typeof window !== 'undefined') window.NaotaChatReactions = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
