/* Per-assistant Resonance (Resonance A1).

   Used in two places:
   - The Partners page, right column of one assistant (workspace.js calls `mount`): the Resonance
     state, the state of the open session, what the engine can do, and the "Assistant's goals" box
     (each goal is a chat-resonance.js card, so Approve, Pause, Cancel... share one path).
   - The Settings page (#resonanceBlock): how many assistants are on, the way to the Partners page,
     and the "Waiting to be assigned" list for goals created before A1.
   - T0 team chat: the per-assistant switch sits on the assistant's ROW in the left column of the
     Partners page (`rowToggleHtml`, `toggleAgent`), the single place for it; the right panel and the
     Settings page only show the state.

   The switch changes ONLY through the owner's API (/resonance/agents/toggle); no brain tool can
   reach it. Turning it on inside a session opened before the assistant got its key (common when an
   assistant is recreated under the same name) makes the server answer `needs_new_session` (A1
   review round 2, P2): say so and offer a button for a new chat, never move the old session.

   `panelHtml`, `settingsHtml` and `toggleNote` are pure (no DOM, no network) for node tests. */
(function () {
	'use strict';

	function inBrowser() {
		return typeof window !== 'undefined';
	}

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

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	// The "i" button (info-tip.js): when present, the explanation hides behind a button next to the
	// title; without it (node tests) the text is drawn as is.
	function infoKit() {
		return inBrowser() ? window.NaotaInfo : null;
	}

	function infoButton() {
		var kit = infoKit();
		return kit ? kit.btn(tw('info.more')) : '';
	}

	function infoBlock(html) {
		var kit = infoKit();
		return kit ? kit.body(html) : '<div class="info-body">' + html + '</div>';
	}

	function activeBrain() {
		try {
			var sessions = inBrowser() && window.NaotaSessions;
			if (sessions && sessions.brain) return sessions.brain();
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (e) {
			return 'brain';
		}
	}

	function isOn(row) {
		return Boolean(row.enabled) && row.status === 'active';
	}

	/* The explanation line for the assistant's state and the open session. Returns a KEY (like
	   stateKey); the text is only drawn inside the (i) block of panelHtml. */
	function toggleNoteKey(agent, session) {
		if (!agent || agent.status === 'missing') return 'resonance.a1_missing';
		if (agent.status === 'retired') return 'resonance.a1_retired';
		if (!agent.enabled) return 'resonance.a1_off_note';
		return session === 'needs_new_session'
			? 'resonance.a1_needs_new_session'
			: 'resonance.a1_on_note';
	}

	function noteLine(text, cls) {
		var classes = cls ? 'rsa-sub ' + cls : 'rsa-sub';
		return '<div class="' + classes + '">' + esc(text) + '</div>';
	}

	/* Warnings from the assistant's engine (A1 design section 2): goal setting, background work. The
	   "chat output not received" note lives in the (i) block of panelHtml. */
	function supportHtml(support) {
		var caps = support || {};
		if (caps.goal === false) {
			return '<div class="rsa-warn">' + esc(tw('resonance.a1_engine_no_goal')) + '</div>';
		}
		// A4 (section 6.1): an engine that can submit through the hub tool is told that Naota posts,
		// and only once the owner allowed the target file.
		if (caps.submit_tool) return noteLine(tw('resonance.a4_engine_submit'));
		return '';
	}

	/* T0 team chat (team-chat-design section 10): the Resonance state of ONE assistant in words, for its
	   row in the left column of the Partners page. Never by colour alone. */
	function stateKey(row) {
		var item = row || {};
		switch (item.status) {
			case 'missing':
				return 'resonance.t0_state_missing';
			case 'retired':
				return 'resonance.t0_state_retired';
			default:
				return item.enabled && item.status === 'active'
					? 'resonance.t0_state_on'
					: 'resonance.t0_state_off';
		}
	}

	/* The switch on an assistant's row: the ONLY place each assistant is turned on or off. No data
	   draws nothing (the state is never guessed). `missing` and `retired` have no switch but a button
	   that opens the right panel, where A1's two confirm buttons are. */
	function rowToggleHtml(row, opts) {
		if (!row || !row.slug) return '';
		var options = opts || {};
		var saving = Boolean(options.saving);
		var label = saving ? tw('resonance.t0_saving') : tw(stateKey(row));
		var slug = esc(row.slug);
		if (row.status === 'missing' || row.status === 'retired') {
			return (
				'<button type="button" class="ws-rs ws-rs-confirm" data-rs-open="' +
				slug +
				'"><span class="ws-rs-text">' +
				esc(label) +
				'</span></button>'
			);
		}
		var on = isOn(row);
		// The state in words ("Auto: On") leads the label for screen readers and the tooltip; the eye
		// sees the short "Auto" label and the switch colour, inside the assistant card (bottom right).
		// On is Naota orange, off is grey. While saving it is locked and says "Saving".
		var aria = esc(
			tw(stateKey(row)) + ' · ' + tw('resonance.t0_toggle_aria', { name: row.name || row.slug }),
		);
		var labelCls = 'ws-rs ws-auto' + (on ? ' is-on' : '') + (saving ? ' is-saving' : '');
		var shown = saving ? label : tw('resonance.auto_label');
		var lockAttr = options.saving || options.locked ? ' disabled' : '';
		return (
			'<label class="' +
			labelCls +
			'" title="' +
			aria +
			'"><span class="ws-rs-text">' +
			esc(shown) +
			'</span><span class="toggle toggle-sm"><input type="checkbox" class="ws-rs-toggle" data-rs="' +
			slug +
			'" role="switch" aria-checked="' +
			(on ? 'true' : 'false') +
			'" aria-label="' +
			aria +
			'"' +
			(on ? ' checked' : '') +
			lockAttr +
			'><span></span></span></label>'
		);
	}

	/* 2026-11-11 (owner report: 17 assistants of one Store pack, answered one card at a time): the
	   assistants waiting for "same assistant?", grouped by the Store pack that placed their file. Only a
	   pack with two or more waiting becomes a group; a single one is answered on its own card.
	   `rows`: the agents of GET /resonance/agents. */
	function missingByPack(rows) {
		var groups = {};
		var seen = [];
		(rows || []).forEach(function (row) {
			if (!row || row.status !== 'missing' || !row.pack) return;
			var group = groups[row.pack];
			if (!group) {
				group = groups[row.pack] = { pack: row.pack, name: row.pack_name || row.pack, n: 0 };
				seen.push(row.pack);
			}
			group.n += 1;
		});
		var result = [];
		seen.forEach(function (pack) {
			if (groups[pack].n >= 2) result.push(groups[pack]);
		});
		return result;
	}

	/* One line per pack under the filter bar of the Partners page: how many wait, and ONE button that
	   answers "same assistant" for all of them. What that means sits behind the (i). `saving`:
	   { packId: true } while a request is out (the button is locked and says so). */
	function packConfirmHtml(groups, saving) {
		var busyPacks = saving || {};
		return (groups || [])
			.map(function (group) {
				var busy = Boolean(busyPacks[group.pack]);
				var text = tw('resonance.pack_confirm_text', { n: group.n, pack: group.name });
				var btnText = tw(busy ? 'resonance.t0_saving' : 'resonance.pack_confirm_btn');
				return (
					'<div class="ws-tag-note ws-pack-confirm" role="status"><span class="ws-pack-confirm-text">' +
					esc(text) +
					infoButton() +
					'</span>' +
					infoBlock(noteLine(tw('resonance.pack_confirm_info'))) +
					'<button type="button" class="ws-btn primary ws-pack-confirm-btn" data-pack-confirm="' +
					esc(group.pack) +
					'"' +
					(busy ? ' disabled' : '') +
					'>' +
					esc(btnText) +
					'</button></div>'
				);
			})
			.join('');
	}

	/* 2026-11-14 (owner: turning Auto on means accepting full access, action rights included):
	   switching Auto ON is the consent, so it asks once, in plain words, what full access means. Never
	   asked for an assistant that is already on. */
	function onConfirmText(row) {
		if (!row || isOn(row)) return '';
		return tw('resonance.t0_on_confirm', { name: row.name || row.slug });
	}

	/* Ask again before turning OFF while the assistant still has open goals (A1 contract: it stops at
	   the next step). None open: no question. */
	function offConfirmText(row) {
		var open = Number((row || {}).goals_open || 0);
		if (!row || !row.enabled || open <= 0) return '';
		return tw('resonance.t0_off_confirm', { name: row.name || row.slug, n: open });
	}

	function infoNotes(item, session, sup, supWarn) {
		var noChat = !supWarn && (item.support || {}).chat_output === false;
		var noteFor = item.status === 'unregistered' ? { status: 'active', enabled: false } : item;
		var engineLine = '';
		if (noChat) engineLine = noteLine(tw('resonance.a1_engine_no_chat_output'));
		else if (!supWarn) engineLine = sup;
		return (
			noteLine(tw('resonance.auto_desc'), 'rsa-desc') +
			noteLine(tw('resonance.t0_where')) +
			noteLine(tw('resonance.auto_full'), 'rsa-note') +
			noteLine(tw(toggleNoteKey(noteFor, session)), 'rsa-note') +
			engineLine +
			(isOn(item) ? noteLine(tw('resonance.verify_note'), 'rsa-note rsa-verify') : '')
		);
	}

	function confirmButtonsHtml() {
		return (
			'<div class="rsa-acts"><button type="button" class="ws-btn rsa-confirm" data-same="1">' +
			esc(tw('resonance.a1_confirm_same')) +
			'</button><button type="button" class="ws-btn rsa-confirm" data-same="0">' +
			esc(tw('resonance.a1_confirm_new')) +
			'</button></div>'
		);
	}

	/* The Resonance block of ONE assistant. `row`: one item of GET /resonance/agents (or null before it
	   loads), `session`: ready | needs_new_session | not_this_agent | null, `goals`: GET
	   /resonance/goals?agent_key=. There is no Reviewer field any more (A5's fixed doer/reviewer
	   pair): a new goal has no reviewer, and checking it is a separate job given to a suitable
	   assistant in the Work tab (the rsa-verify line in the (i) block). Completion criteria, feedback
	   and old review history stay. */
	function panelHtml(row, session, goals, all) {
		var item = row || { status: 'unregistered', enabled: false };
		var on = isOn(item);
		// T0: the switch lives on the assistant's row in the left column (one place only); here only
		// the state in words remains, next to the title. Every explanation (what Auto does, where to
		// turn it on, Auto means full access, the switch note, checking) sits behind the i button.
		// What the owner must do (open a new session, confirm the assistant, engine warning) stays
		// outside, never hidden.
		var sup = supportHtml(item.support);
		var supWarn = sup.indexOf('rsa-warn') >= 0;
		var parts = [
			'<div class="rsa-head"><span class="rsa-title">' +
				esc(tw('resonance.a1_title')) +
				infoButton() +
				'</span><span class="rsa-state">' +
				esc(tw(stateKey(item))) +
				'</span></div>',
			infoBlock(infoNotes(item, session, sup, supWarn)),
		];
		if (on && session === 'needs_new_session') {
			parts.push(
				'<button type="button" class="ws-btn rsa-new-session">' +
					esc(tw('resonance.a1_open_new')) +
					'</button>',
			);
		}
		if (item.status === 'missing') parts.push(confirmButtonsHtml());
		if (supWarn) parts.push(sup);
		var shownGoals = (goals || []).filter(function (goal) {
			return goal && goal.goal_id;
		});
		// No goals means nothing to show, not a "no goals yet" line.
		if (shownGoals.length) {
			parts.push('<div class="rsa-goals-title">' + esc(tw('resonance.a1_goals_title')) + '</div>');
		}
		shownGoals.forEach(function (goal) {
			parts.push('<div class="rs-card rsa-card" data-goal="' + esc(goal.goal_id) + '"></div>');
		});
		return parts.join('');
	}

	/* The A3 "Lessons" list (proposals, active lessons with Revoke, history) is no longer in the
	   assistant's column. Nobody used it; lessons are handled in chat through the naota_memory tool.
	   Method lessons still show up as cards in the chat itself (chat-resonance.js). */

	function waitingGoalHtml(goal, assignable) {
		var choices = assignable
			.map(function (agent) {
				return (
					'<option value="' +
					esc(agent.agent_key) +
					'">' +
					esc(agent.name || agent.slug) +
					'</option>'
				);
			})
			.join('');
		return (
			'<div class="rsa-wait" data-goal="' +
			esc(goal.goal_id) +
			'" data-rev="' +
			esc(goal.revision) +
			'"><div class="rsa-wait-text">' +
			esc(goal.understanding || goal.goal_id) +
			'</div><select class="rsa-assign-pick"><option value="">' +
			esc(tw('resonance.a1_pick_agent')) +
			'</option>' +
			choices +
			'</select><button type="button" class="ws-btn rsa-assign">' +
			esc(tw('resonance.a1_assign')) +
			'</button></div>'
		);
	}

	/* The block on the Settings page (T0): only a summary and the way to the Partners page, where each
	   assistant is turned on or off. Assistants whose file is gone are still listed in words; orphan
	   keys; goals waiting to be assigned, each with an assistant picker. */
	function settingsHtml(data, unassigned) {
		var info = data || {};
		var agents = info.agents || [];
		var onCount = agents.filter(function (agent) {
			return agent && isOn(agent);
		}).length;
		// What Auto does sits behind the (i) at the end of the first line (summary or empty note).
		var out = agents.length
			? '<div class="opt-sub rsa-summary">' +
				esc(tw('resonance.t0_settings_summary', { n: onCount })) +
				infoButton() +
				'</div>'
			: '<div class="opt-sub">' + esc(tw('resonance.a1_settings_empty')) + infoButton() + '</div>';
		out += infoBlock('<div class="opt-sub">' + esc(tw('resonance.a1_settings_desc')) + '</div>');
		if (agents.length) {
			out +=
				'<button type="button" class="ws-btn rsa-goto-ws">' +
				esc(tw('resonance.t0_settings_manage')) +
				'</button>';
		}
		agents.forEach(function (agent) {
			if (!agent || agent.status !== 'missing') return;
			var openNote = agent.goals_open
				? ' · ' + esc(tw('resonance.a1_goals_open', { n: agent.goals_open }))
				: '';
			out +=
				'<div class="opt-sub rsa-warn">' +
				esc(agent.name || agent.slug) +
				' ' +
				esc(tw('resonance.a1_missing_short')) +
				openNote +
				'</div>';
		});
		(info.orphans || []).forEach(function (orphan) {
			var text = tw('resonance.a1_orphan', { slug: orphan.slug, n: orphan.goals_open || 0 });
			out += '<div class="opt-sub rsa-warn">' + esc(text) + '</div>';
		});
		var waiting = (unassigned || []).filter(function (goal) {
			return goal && goal.goal_id;
		});
		if (waiting.length) {
			var assignable = agents.filter(function (agent) {
				return agent.status === 'active' && agent.agent_key;
			});
			out +=
				'<div class="popover-label rsa-wait-title">' +
				esc(tw('resonance.a1_unassigned_title')) +
				infoButton() +
				'</div>' +
				infoBlock('<div class="opt-sub">' + esc(tw('resonance.a1_unassigned_desc')) + '</div>');
			waiting.forEach(function (goal) {
				out += waitingGoalHtml(goal, assignable);
			});
		}
		if (info.legacy_brain_switch) {
			out += '<div class="opt-sub rsa-sub">' + esc(tw('resonance.a1_legacy_note')) + '</div>';
		}
		return out;
	}

	// ───────────── the part that runs in the browser ─────────────

	function asResult(res) {
		return res.json().then(function (body) {
			return { code: res.status, j: body };
		});
	}

	function readJson(url) {
		return fetch(url, { credentials: 'same-origin' }).then(asResult);
	}

	function sendJson(url, body) {
		return fetch(url, {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body || {}),
		}).then(asResult);
	}

	function q(value) {
		return encodeURIComponent(value);
	}

	function announceAgentsChanged() {
		try {
			window.dispatchEvent(new CustomEvent('naota:resonance-agents-changed'));
		} catch (e) {}
	}

	var view = { host: null, slug: '', sessionId: '', onNewSession: null, ticket: 0 };

	/* The page's open session (changes when the owner opens another chat), else the session the block
	   was mounted with. */
	function openSessionId() {
		try {
			var sessions = window.NaotaSessions;
			var open = sessions && sessions.current && sessions.current();
			if (open) return String(open);
		} catch (e) {}
		return view.sessionId;
	}

	/* Draw the block of assistant `opts.slug` into `host`. Calling again (another assistant, another
	   session) redraws from scratch; an older load still in flight is ignored thanks to `ticket`. */
	function mount(host, opts) {
		if (!host) return Promise.resolve();
		var options = opts || {};
		view.host = host;
		view.slug = String(options.slug || '');
		view.onNewSession = options.onNewSession || null;
		view.sessionId = String(options.sessionId || '');
		return refresh();
	}

	function fillGoalCards(host, goals) {
		var cards = window.NaotaResonance;
		if (!cards) return;
		goals.forEach(function (goal) {
			var card = host.querySelector('.rsa-card[data-goal="' + goal.goal_id + '"]');
			if (!card) return;
			card._goal = goal;
			card.innerHTML = cards.viewHtml(goal);
		});
	}

	/* Redraw from the state the HOST returns, the open session's state included (A1 integration
	   review, P2): reloading, switching session, or turning it on in Settings and coming back always
	   asks the host again; the result of an earlier toggle is never kept in memory. */
	function refresh() {
		var host = view.host;
		if (!host || !view.slug) return Promise.resolve();
		var ticket = ++view.ticket;
		var sid = openSessionId();
		view.lastSid = sid;
		var stale = function () {
			return ticket !== view.ticket;
		};
		var agentsUrl =
			'/resonance/agents?brain=' +
			q(activeBrain()) +
			'&slug=' +
			q(view.slug) +
			(sid ? '&session_id=' + q(sid) : '');
		return readJson(agentsUrl)
			.then(function (res) {
				if (stale()) return;
				var body = res.j || null;
				var session = (body && body.session) || null;
				var agents = (body && body.agents) || [];
				var row =
					agents.filter(function (agent) {
						return agent.slug === view.slug;
					})[0] || null;
				var key = row && row.agent_key;
				var goalsLoad = key
					? readJson('/resonance/goals?brain=' + q(activeBrain()) + '&agent_key=' + q(key))
					: Promise.resolve({ j: { goals: [] } });
				return goalsLoad.then(function (goalsRes) {
					if (stale()) return;
					var goals = (goalsRes.j && goalsRes.j.goals) || [];
					host.innerHTML = panelHtml(row, session, goals, agents);
					bindPanel(host, row);
					fillGoalCards(host, goals);
				});
			})
			.catch(function () {
				if (!stale()) host.innerHTML = noteLine(tw('resonance.unavailable'));
			});
	}

	function failedResult(res) {
		return { ok: false, error: String((res.j && res.j.error) || tw('resonance.failed')) };
	}

	function succeeded(res) {
		return res.code === 200 && res.j && res.j.ok;
	}

	/* Always fires the reload event, so every place loads the REAL state again, even after an error
	   (409 assistant needs confirming, network drop). */
	function settleWith(request, onOk) {
		return request.then(
			function (res) {
				var out = succeeded(res) ? onOk(res) : failedResult(res);
				announceAgentsChanged();
				return out;
			},
			function () {
				announceAgentsChanged();
				return { ok: false, error: tw('resonance.failed') };
			},
		);
	}

	/* T0: turn ONE assistant on or off from its row in the left column (or the team member list).
	   No session_id is sent: the right panel asks the host again about the open session. ok only
	   when the server confirms. */
	function toggleAgent(slug, enabled) {
		var request = sendJson('/resonance/agents/toggle?brain=' + q(activeBrain()), {
			slug: slug,
			enabled: !!enabled,
		});
		return settleWith(request, function () {
			return { ok: true, error: '' };
		});
	}

	/* "Same assistant" for every waiting assistant of one Store pack. The server works out the set
	   itself; like toggleAgent it always fires the reload event, so every place shows the REAL state. */
	function confirmPack(packId) {
		var request = sendJson('/resonance/agents/confirm?brain=' + q(activeBrain()), {
			pack: packId,
			same: true,
		});
		return settleWith(request, function (res) {
			return { ok: true, error: '', confirmed: Number(res.j.confirmed) || 0 };
		});
	}

	function bindPanel(host, row) {
		var newSession = host.querySelector('.rsa-new-session');
		if (newSession) {
			newSession.addEventListener('click', function () {
				// A new session goes the page's own way; the page mounts the block again with it and the
				// host says whether it can be used.
				if (!view.onNewSession) return;
				Promise.resolve(view.onNewSession()).then(function () {
					refresh();
				});
			});
		}
		host.querySelectorAll('.rsa-confirm').forEach(function (btn) {
			btn.addEventListener('click', function () {
				if (!row || !row.agent_key) return;
				var same = btn.getAttribute('data-same') === '1';
				if (!same && !window.confirm(tw('resonance.a1_confirm_new_q'))) return;
				// T0: tell this tab first (the row in the left column changes at once, without waiting for
				// the WS frame), then redraw this panel.
				sendJson('/resonance/agents/confirm?brain=' + q(activeBrain()), {
					agent_key: row.agent_key,
					same: same,
				}).then(
					function () {
						announceAgentsChanged();
						refresh();
					},
					function () {
						refresh();
					},
				);
			});
		});
	}

	// Open the Assistants tab directly (NaotaNav.go lands on the remembered tab, maybe Workflows).
	// workspace.js is a lazy file: load its group first, then open the tab.
	function openAssistantsTab() {
		var openTab = function () {
			try {
				var workspace = window.NaotaWorkspace;
				if (workspace && workspace.openTab) window.NaotaWorkspace.openTab('agent');
				else window.NaotaNav.go('workspace');
			} catch (e) {}
		};
		try {
			if (window.NaotaNapCham) window.NaotaNapCham.goi('congviec', openTab);
			else openTab();
		} catch (e) {}
	}

	function assignGoal(btn, reload) {
		var waitRow = btn.closest('.rsa-wait');
		var pick = waitRow && waitRow.querySelector('.rsa-assign-pick');
		if (!pick || !pick.value) return;
		btn.disabled = true;
		var url =
			'/goals/' + q(waitRow.getAttribute('data-goal')) + '/assign?brain=' + q(activeBrain());
		sendJson(url, {
			agent_key: pick.value,
			expected_revision: Number(waitRow.getAttribute('data-rev')) || 0,
		})
			.then(function (res) {
				if (res.code !== 200) {
					var why = (res.j && res.j.error) || tw('resonance.failed');
					waitRow.insertAdjacentHTML('beforeend', '<div class="rsa-warn">' + esc(why) + '</div>');
				}
				reload();
			})
			.catch(reload);
	}

	/* Settings page: reloaded each time the block is opened or hovered, since the chosen brain may
	   have changed. */
	function startSettings() {
		var block = document.getElementById('resonanceBlock');
		var host = document.getElementById('resonanceAgents');
		if (!block || !host) return;
		var loading = false;
		function reload() {
			if (loading) return;
			loading = true;
			var brainParam = q(activeBrain());
			readJson('/resonance/agents?brain=' + brainParam)
				.then(function (res) {
					var info = res.j || {};
					var goalsLoad = info.unassigned
						? readJson('/resonance/goals?brain=' + brainParam + '&unassigned=1')
						: Promise.resolve({ j: { goals: [] } });
					return goalsLoad.then(function (goalsRes) {
						host.innerHTML = settingsHtml(info, (goalsRes.j && goalsRes.j.goals) || []);
					});
				})
				.catch(function () {})
				.then(function () {
					loading = false;
				});
		}
		host.addEventListener('click', function (ev) {
			var target = ev.target;
			var canClosest = target && target.closest;
			// T0: assistants are switched on the Partners page; Settings only points the way there.
			if (canClosest && target.closest('.rsa-goto-ws')) return openAssistantsTab();
			var btn = canClosest && target.closest('.rsa-assign');
			if (btn) assignGoal(btn, reload);
		});
		block.addEventListener('mouseenter', reload);
		block.addEventListener('focusin', function (ev) {
			if (!host.contains(ev.target)) reload();
		});
		// An assistant was just switched in this tab or another (WS frame resonance_agents): the
		// summary follows.
		window.addEventListener('naota:resonance-agents-changed', reload);
		reload();
	}

	if (typeof document !== 'undefined' && document.addEventListener) {
		if (document.readyState === 'loading')
			document.addEventListener('DOMContentLoaded', startSettings);
		else startSettings();
	}

	function mountedAndShown() {
		return Boolean(view.host && view.host.isConnected);
	}

	if (inBrowser() && window.addEventListener) {
		// The owner opened another chat of the same assistant (History tab): ask the host whether the
		// NEW session can use Resonance.
		window.addEventListener('naota:sessions-changed', function () {
			if (mountedAndShown() && openSessionId() !== view.lastSid) refresh();
		});
		// T0: the switch on an assistant row (or another tab) just changed: the right panel asks again.
		window.addEventListener('naota:resonance-agents-changed', function () {
			if (mountedAndShown()) refresh();
		});
	}

	var api = {
		mount: mount,
		refresh: refresh,
		panelHtml: panelHtml,
		rowToggleHtml: rowToggleHtml,
		stateKey: stateKey,
		offConfirmText: offConfirmText,
		onConfirmText: onConfirmText,
		toggleAgent: toggleAgent,
		missingByPack: missingByPack,
		packConfirmHtml: packConfirmHtml,
		confirmPack: confirmPack,
		settingsHtml: settingsHtml,
		toggleNoteKey: toggleNoteKey,
		supportHtml: supportHtml,
	};
	if (inBrowser()) window.NaotaResonanceAgent = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
