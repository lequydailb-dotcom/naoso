// chat-lenh.js - runs the SYSTEM "/" commands of the web chat: /help /status /model /brain /retry
// /usage /tasks /compact /plan /memory /export /goal.
//
// chat-slash.js only RECOGNISES commands (parsing, menu, routing) and must stay testable in plain
// node. This file EXECUTES them, which means talking to the server, switching models and
// downloading files, so it needs the DOM and fetch. The formatting helpers and the /goal decision
// are still pure functions exported through module.exports for tests/js/test_chat_lenh.js.
//
// The Naota server does the work itself instead of borrowing Claude Code's built-in commands: the
// API engines, Codex, Grok and Antigravity have no /compact or /plan of their own, and Naota's
// abilities must not depend on which brain is selected.
//
// A command's answer is drawn as a LOCAL bubble (appendLenhReply in app.js): it is neither sent to
// the model nor saved in the conversation. /plan, /goal and /retry are the exceptions, they send
// a real message.
(function () {
	'use strict';

	// Round limits for /goal. The model only SUGGESTS "not finished yet"; this code decides whether
	// another round runs, and without a ceiling an unreachable goal would burn tokens forever.
	var GOAL_TOI_DA = 5; // five rounds, then stop and say why (owner request)
	// Since 2026-11-16 each owner message typed during a goal buys one more round, never past this.
	var GOAL_HARD_CEILING = 10;
	// Owner additions a goal keeps (oldest dropped first), matching the server block.
	var GOAL_ADDITIONS_KEPT = 5;
	var GOAL_MARKER_RE = /<!--\s*NAOTA_GOAL:\s*([\s\S]*?)\s*-->/g;
	// Hidden line the server writes into the block of an automatic round (lenh_he_thong.GOAL_ROUND_TAG).
	var ROUND_TAG_RE = /<!--\s*NAOTA_GOAL_ROUND:\s*(\{[\s\S]*?\})\s*-->/;
	var CONTROL_BLOCK_RE = /<!--\s*NAOTA_[A-Z_]+:[\s\S]*?-->/g;
	var COMBINING_MARKS_RE = /[\u0300-\u036f]/g;
	var STOP_WORDS = ['clear', 'off', 'stop', 'tat', 'xoa', 'huy'];
	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	// Text comes from the dictionary: window.t in the browser, vi.json read directly under node
	// (tests have no window). The helper is called `tw`, not `t`, because test_i18n scans the
	// literal tw(...) calls to make sure every key exists in vi.json.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var template = require('./i18n/vi.json')[key];
			if (template == null) return key;
			return String(template).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}

	// ===================== PURE HELPERS (tested in node) =====================

	function asText(value) {
		return String(value == null ? '' : value);
	}

	function clip300(value) {
		return String(value || '')
			.trim()
			.slice(0, 300);
	}

	// Pull the hidden NAOTA_GOAL line out of an answer. The LAST line wins; a broken one (bad JSON,
	// `done` not a boolean) counts as absent, and the caller then STOPS rather than guess "not done".
	function tachMucTieu(text) {
		var raw = asText(text);
		if (raw.indexOf('NAOTA_GOAL') === -1) return { clean: raw, goal: null };
		var verdict = null;
		var stripped = raw.replace(GOAL_MARKER_RE, function (_whole, json) {
			verdict = null;
			try {
				var parsed = JSON.parse(json);
				if (parsed && typeof parsed.done === 'boolean') {
					verdict = { done: parsed.done, left: clip300(parsed.left) };
					// "blocked": the model cannot go on (missing permission, tool, connection or data).
					var blocker = clip300(parsed.blocked);
					if (blocker && !parsed.done) verdict.blocked = blocker;
				}
			} catch (e) {
				/* malformed block: ignored */
			}
			return '';
		});
		return { clean: stripped.replace(/\n{3,}/g, '\n\n').trim(), goal: verdict };
	}

	// Round info {v, n, left} of an automatic /goal round, read from its raw saved user message.
	// Null for anything else, round 1 included (that is the owner's own /goal message).
	function docVong(text) {
		var found = ROUND_TAG_RE.exec(asText(text));
		if (!found) return null;
		try {
			var info = JSON.parse(found[1]);
			var round = +info.v;
			var limit = +info.n;
			if (round >= 2 && limit >= round) return { v: round, n: limit, left: clip300(info.left) };
			return null;
		} catch (e) {
			return null;
		}
	}

	function escHtml(value) {
		return asText(value).replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	// The collapsible "Naota nudged itself to continue" line. `active`: the goal is still running,
	// so its Stop goal button works; otherwise the button is drawn disabled.
	function vongHtml(round, active) {
		if (!round) return '';
		var detail = round.left
			? tw('lenh.goal_round_left', { left: round.left })
			: tw('lenh.goal_round_noleft_detail');
		var summary = tw('lenh.goal_round_line', { v: round.v, n: round.n });
		return (
			'<details class="goal-round"><summary>' +
			escHtml(summary) +
			'</summary><div class="goal-round-left">' +
			escHtml(detail) +
			'</div></details><button type="button" class="goal-round-stop"' +
			(active ? '' : ' disabled') +
			'>' +
			escHtml(tw('lenh.goal_stop_btn')) +
			'</button>'
		);
	}

	function normalized(value) {
		return String(value || '')
			.toLowerCase()
			.replace(/\s+/g, ' ')
			.trim();
	}

	function stop(reason, extra) {
		var verdict = { act: 'dung', ly: reason };
		if (extra) Object.keys(extra).forEach((k) => (verdict[k] = extra[k]));
		return verdict;
	}

	// After ONE /goal round: continue or stop, and why. `st` = {vong, toiDa, left, moi},
	// `ket` = {loi, hoiLai, marker}. The gates run in safety order: an error or a question back
	// comes first, because then the owner needs to speak, not Naota to run again.
	function quyetDinhVongTiep(st, ket) {
		var outcome = ket || {};
		if (outcome.loi) return stop('loi');
		if (outcome.hoiLai) return stop('hoi_lai');
		var marker = outcome.marker;
		if (!marker) return stop('khong_bao');
		// st.moi: the owner added to the goal during this round and the round never read it
		// (2026-11-16). Its "done" was judged without that addition, so one more round runs.
		if (marker.done && !st.moi) return stop('dat');
		// Only the owner can lift a block; another round would just fail the same way.
		if (marker.blocked) return stop('khong_lam_duoc', { why: marker.blocked });
		if (st.vong >= st.toiDa) return stop('het_vong');
		// The same "still missing" two rounds running means no progress, only spent tokens.
		var sameGap = st.left && marker.left && normalized(st.left) === normalized(marker.left);
		if (!st.moi && sameGap) return stop('khong_tien_trien', { left: marker.left });
		return { act: 'tiep', left: marker.left || '' };
	}

	function gonSo(n) {
		var value = +n || 0;
		var units = [
			[1e6, 1e7, 'M'],
			[1e3, 1e4, 'k'],
		];
		for (var i = 0; i < units.length; i++) {
			var u = units[i];
			if (value >= u[0]) return (value / u[0]).toFixed(value >= u[1] ? 0 : 1) + u[2];
		}
		return String(Math.round(value));
	}

	function dollars(amount) {
		return '$' + (+amount || 0).toFixed(2);
	}

	function shorten(value, max) {
		var text = String(value || '');
		return text.length <= max ? text : text.slice(0, max - 1) + '…';
	}

	function dinhDangTrangThai(d) {
		var info = d || {};
		var level = info.pinned ? tw('lenh.st_pin') : tw('lenh.st_follow');
		var engine = tw('lenh.st_engine', {
			nha: info.provider_label || info.provider || '?',
			model: info.model || tw('lenh.st_default_model'),
			muc: level,
		});
		var chat = tw('lenh.st_chat_none');
		if (info.msg_count) {
			chat = tw('lenh.st_chat', { n: info.msg_count });
			if (info.compact_count) chat += ', ' + tw('lenh.st_compacted', { n: info.compact_count });
		}
		var bullets = [engine, tw('lenh.st_brain', { ten: info.brain || '' }), chat];
		if (info.last_input_tokens) {
			bullets.push(tw('lenh.st_ctx', { tok: gonSo(info.last_input_tokens) }));
		}
		bullets.push(info.running ? tw('lenh.st_busy_yes') : tw('lenh.st_busy_no'));
		if (info.version) bullets.push(tw('lenh.st_version', { v: info.version }));
		return [tw('lenh.st_title')]
			.concat(
				bullets.map(function (b) {
					return '- ' + b;
				}),
			)
			.join('\n');
	}

	function usageLine(label, totals) {
		var sums = totals || {};
		if (!sums.turns) return '- ' + tw('lenh.us_none', { nhan: label });
		var spend = (+sums.cost || 0) > 0 ? tw('lenh.us_cost', { tien: dollars(sums.cost) }) : '';
		var line = tw('lenh.us_line', {
			nhan: label,
			luot: sums.turns,
			vao: gonSo(sums.in),
			ra: gonSo(sums.out),
			chi: spend,
		});
		return '- ' + line;
	}

	function dinhDangMucDung(d) {
		var info = d || {};
		var today = info.today || {};
		var lines = [tw('lenh.us_title'), usageLine(tw('lenh.us_today'), today.total)];
		(today.items || []).slice(0, 5).forEach(function (item) {
			var tokens = gonSo((item.in || 0) + (item.out || 0));
			var detail = tw('lenh.us_item', { luot: item.turns || 0, tok: tokens });
			lines.push('  - ' + (item.provider || '?') + ' ' + (item.model || '') + ': ' + detail);
		});
		lines.push(usageLine(tw('lenh.us_all'), (info.all_time || {}).total));
		var router = info.openrouter;
		if (router && router.remaining != null) {
			lines.push('- ' + tw('lenh.us_or', { tien: dollars(router.remaining) }));
		}
		lines.push('', tw('lenh.us_foot'));
		return lines.join('\n');
	}

	function dinhDangViec(d, moi) {
		var board = d || {};
		var perGroup = moi || 5;
		var columns = board.columns || {};
		var lines = [tw('lenh.tk_title')];
		if (board.orchestration === 'off') lines.push(tw('lenh.tk_off'));
		else if (board.orchestration === 'manual') lines.push(tw('lenh.tk_manual'));
		var queued = tw('lenh.tk_queue');
		var groups = [
			['running', tw('lenh.tk_running')],
			['blocked', tw('lenh.tk_blocked')],
			['review', tw('lenh.tk_review')],
			['ready', queued],
			['todo', queued],
			['triage', queued],
		];
		var shownAny = false;
		groups.forEach(function (group) {
			var tasks = columns[group[0]] || [];
			if (!tasks.length) return;
			shownAny = true;
			lines.push('', '**' + group[1] + ' (' + tasks.length + ')**');
			tasks.slice(0, perGroup).forEach(function (task) {
				lines.push('- ' + shorten(task.title || task.id || '?', 70));
			});
			var hidden = tasks.length - perGroup;
			if (hidden > 0) lines.push('- ' + tw('lenh.tk_more', { n: hidden }));
		});
		if (!shownAny) lines.push(tw('lenh.tk_empty'));
		if (board.completed_24h) lines.push('', tw('lenh.tk_done24', { n: board.completed_24h }));
		lines.push('', tw('lenh.tk_foot'));
		return lines.join('\n');
	}

	// MEMORY.md sits in memory/ and its links are relative to that folder, while the chat resolves
	// relative links from the brain root. Without the prefix every link in the bubble goes nowhere.
	function vaLinkBoNho(md) {
		return String(md || '').replace(/\]\((?!https?:|mailto:|\/|#)([^)\s]+)\)/g, '](memory/$1)');
	}

	function dinhDangBoNho(d) {
		var info = d || {};
		var body = String(info.text || '').trim();
		if (!body) return tw('lenh.mem_empty');
		var lines = [tw('lenh.mem_title', { ten: info.brain || '' })];
		if (info.facts) lines.push(tw('lenh.mem_facts', { n: info.facts }));
		lines.push('', vaLinkBoNho(body));
		if (info.cat_bot) lines.push('', tw('lenh.mem_cut'));
		return lines.join('\n');
	}

	// Drop every <!-- NAOTA_...: ... --> control block from Naota's messages before export. They are
	// invisible in the chat but would show up verbatim in the markdown file.
	function boKhoiDieuKhien(s) {
		return String(s || '')
			.replace(CONTROL_BLOCK_RE, '')
			.replace(/\n{3,}/g, '\n\n')
			.trim();
	}

	function dinhDangXuat(sess, gio, lamSachTinNguoi) {
		var chat = sess || {};
		var cleanUser =
			lamSachTinNguoi ||
			function (x) {
				return x;
			};
		var out = [
			'# ' + (chat.title || 'Naota'),
			'',
			'_' + tw('lenh.ex_head', { gio: gio || '' }) + '_',
		];
		(chat.messages || []).forEach(function (msg) {
			var fromUser = msg.role === 'user';
			if (!fromUser && msg.role !== 'assistant') return;
			var body = fromUser ? cleanUser(msg.content || '') : boKhoiDieuKhien(msg.content || '');
			var trimmed = String(body).trim();
			if (!trimmed) return;
			out.push('', '## ' + (fromUser ? tw('lenh.ex_you') : 'Naota'), '', trimmed);
		});
		return out.join('\n') + '\n';
	}

	function tenFileXuat(title, ngay) {
		var slug = String(title || '')
			.normalize('NFD')
			.replace(COMBINING_MARKS_RE, '')
			.replace(/[\u0111\u0110]/g, 'd')
			.toLowerCase()
			.replace(/[^a-z0-9]+/g, '-')
			.replace(/^-+|-+$/g, '')
			.slice(0, 40);
		return 'naota-' + (slug || 'hoi-thoai') + '-' + (ngay || '') + '.md';
	}

	// Name matching in two tiers: an exact name wins, otherwise a partial match. More than one
	// candidate returns `nhieu` and NEVER a guess: switching to the wrong brain means working on
	// someone else's memory.
	function khopTen(ds, q, layTen) {
		var wanted = normalized(q);
		var nameOf = function (item) {
			return normalized(layTen(item));
		};
		var candidates = ds.filter(function (item) {
			return nameOf(item) === wanted;
		});
		if (!candidates.length) {
			candidates = ds.filter(function (item) {
				return nameOf(item).indexOf(wanted) !== -1;
			});
		}
		return candidates.length === 1
			? { hit: candidates[0], nhieu: [] }
			: { hit: null, nhieu: candidates };
	}

	function laLenhTat(arg) {
		var word = normalized(arg).normalize('NFD').replace(COMBINING_MARKS_RE, '');
		return STOP_WORDS.indexOf(word) !== -1;
	}

	// ===================== DOM / NETWORK (browser only) =====================

	function chatApi() {
		return (typeof window !== 'undefined' && window.NaotaChatApi) || null;
	}

	function say(md) {
		var bridge = chatApi();
		if (bridge) bridge.note(md);
	}

	async function fetchJson(url, options) {
		var response = await fetch(url, options);
		var body = null;
		try {
			body = await response.json();
		} catch (e) {
			/* empty body */
		}
		return { ok: response.ok, status: response.status, d: body };
	}

	function currentBrain() {
		var bridge = chatApi();
		return bridge ? bridge.brain() : 'brain';
	}

	// The instruction block lives ONLY on the server (server/lenh_he_thong.py), which Telegram
	// shares, so it is requested from there instead of copied here and left to drift.
	async function fetchBlock(params) {
		var form = new FormData();
		Object.keys(params).forEach(function (name) {
			form.append(name, String(params[name]));
		});
		var res = await fetchJson('/slash/block', { method: 'POST', body: form });
		return (res.ok && res.d && res.d.block) || '';
	}

	function runHelp() {
		var menu = window.NaotaSlash ? window.NaotaSlash.buildMenu([], [], []) : [];
		var lines = [tw('lenh.help_title')];
		menu.forEach(function (item) {
			if (item.kind === 'session' || item.kind === 'system') {
				lines.push('- `/' + item.cmd + '` - ' + item.desc);
			}
		});
		lines.push('', tw('lenh.help_foot'));
		say(lines.join('\n'));
	}

	async function runStatus() {
		var bridge = chatApi();
		var query =
			'?session_id=' +
			encodeURIComponent(bridge.sid() || '') +
			'&brain=' +
			encodeURIComponent(currentBrain());
		var res = await fetchJson('/slash/status' + query);
		say(res.ok ? dinhDangTrangThai(res.d) : tw('lenh.err_net'));
	}

	async function runModel(arg) {
		var bar = window.NaotaModelBar;
		if (!bar) return say(tw('lenh.err_net'));
		if (!arg) {
			// The picker lives in the model bar under the chat; when it is hidden (phone, collapsed)
			// say which model is in use instead of doing nothing.
			if (bar.open()) return;
			var current = bar.hienTai();
			var model = current.model || tw('lenh.st_default_model');
			return say(tw('lenh.model_now', { nha: current.label, model: model }));
		}
		var picked = await bar.chon(arg);
		if (picked.kind === 'one') {
			say(tw('lenh.model_set', { nha: picked.label, model: picked.model }));
		} else if (picked.kind === 'many') {
			say(tw('lenh.model_many', { q: arg, ds: picked.ds.join(', ') }));
		} else {
			say(tw('lenh.model_none', { q: arg }));
		}
	}

	function brainLabel(b) {
		return b.label || b.name;
	}

	async function runBrain(arg) {
		var picker = document.getElementById('graphSource');
		var res = await fetchJson('/brains');
		var brains = (res.d && res.d.brains) || [];
		if (!res.ok || !picker) return say(tw('lenh.err_net'));
		var optionValue = function (b) {
			return b.is_default ? 'brain' : 'path:' + b.path;
		};
		if (!arg) {
			var lines = [tw('lenh.brain_title')];
			brains.forEach(function (b) {
				var mark = optionValue(b) === picker.value ? ' ' + tw('lenh.brain_cur') : '';
				lines.push('- ' + brainLabel(b) + mark);
			});
			lines.push('', tw('lenh.brain_hint'));
			return say(lines.join('\n'));
		}
		// Either the display name (maybe renamed) or the old folder name works.
		var match = khopTen(brains, arg, brainLabel);
		if (!match.hit && match.nhieu.length === 0) {
			match = khopTen(brains, arg, function (b) {
				return b.name;
			});
		}
		if (match.hit) {
			var chosen = optionValue(match.hit);
			picker.value = chosen;
			try {
				localStorage.setItem('naota.graphSource', chosen);
			} catch (e) {
				/* private mode */
			}
			picker.dispatchEvent(new Event('change'));
			return say(tw('lenh.brain_set', { ten: brainLabel(match.hit) }));
		}
		if (match.nhieu.length) {
			var names = match.nhieu.slice(0, 6).map(brainLabel).join(', ');
			return say(tw('lenh.brain_many', { q: arg, ds: names }));
		}
		say(tw('lenh.brain_none', { q: arg }));
	}

	function runRetry() {
		var bridge = chatApi();
		var lastText = bridge.lastUserText();
		if (!lastText) return say(tw('lenh.retry_none'));
		if (bridge.dangChay(bridge.sid())) return say(tw('lenh.busy'));
		bridge.send(lastText);
	}

	async function runUsage() {
		var res = await fetchJson('/usage');
		say(res.ok ? dinhDangMucDung(res.d) : tw('lenh.err_net'));
	}

	async function runTasks() {
		var res = await fetchJson('/kanban?brain=' + encodeURIComponent(currentBrain()));
		say(res.ok ? dinhDangViec(res.d) : tw('lenh.err_net'));
	}

	function compactSuccessText(info, provider) {
		switch (info.cach) {
			case 'tom_tat':
				return tw('lenh.cp_summary', { n: info.da_nen || 0 });
			case 'xoay_mach':
				return tw('lenh.cp_rotate', { nha: provider });
			case 'khong_co_mach':
				return tw('lenh.cp_nothread');
			default:
				return tw('lenh.cp_already');
		}
	}

	async function runCompact() {
		var sid = chatApi().sid();
		if (!sid) return say(tw('lenh.cp_none'));
		var res = await fetchJson('/sessions/' + encodeURIComponent(sid) + '/compact', {
			method: 'POST',
		});
		var info = res.d || {};
		if (res.status === 404) return say(tw('lenh.cp_none'));
		if (res.status === 409) return say(tw('lenh.cp_busy'));
		if (!res.ok) return say(tw('lenh.err_net'));
		var provider = info.provider || '';
		if (info.ok) return say(compactSuccessText(info, provider));
		if (info.ly_do === 'ngan') return say(tw('lenh.cp_short', { n: info.so_tin || 0 }));
		if (info.ly_do === 'khong_ho_tro') return say(tw('lenh.cp_unsupported', { nha: provider }));
		say(tw('lenh.cp_fail'));
	}

	async function runPlan(arg) {
		if (!arg) return say(tw('lenh.plan_need'));
		var block = await fetchBlock({ kind: 'plan' });
		if (!block) return say(tw('lenh.err_net'));
		chatApi().send(arg, { prefix: block });
	}

	async function runMemory() {
		var res = await fetchJson('/slash/memory?brain=' + encodeURIComponent(currentBrain()));
		say(res.ok ? dinhDangBoNho(res.d) : tw('lenh.err_net'));
	}

	function downloadText(fileName, text) {
		var url = URL.createObjectURL(new Blob([text], { type: 'text/markdown;charset=utf-8' }));
		var anchor = document.createElement('a');
		anchor.href = url;
		anchor.download = fileName;
		document.body.appendChild(anchor);
		anchor.click();
		anchor.remove();
		setTimeout(function () {
			URL.revokeObjectURL(url);
		}, 4000);
	}

	// Download one chat as a .md file; returns the file name, or "" when there is nothing to
	// export. Used by /export (the chat on screen) and by "Export as .md" in the history menu.
	async function xuatHoiThoai(sid) {
		if (!sid) return '';
		var bridge = chatApi();
		var res = await fetchJson('/sessions/' + encodeURIComponent(sid));
		if (!res.ok || !res.d || !(res.d.messages || []).length) return '';
		var day = new Date().toISOString().slice(0, 10);
		var markdown = dinhDangXuat(res.d, new Date().toLocaleString(), bridge && bridge.sach);
		var fileName = tenFileXuat(res.d.title, day);
		downloadText(fileName, markdown);
		return fileName;
	}

	async function runExport() {
		var fileName = await xuatHoiThoai(chatApi().sid());
		say(fileName ? tw('lenh.ex_done', { ten: fileName }) : tw('lenh.ex_none'));
	}

	// ---- /goal ----
	// One goal per chat, stored by chat-goal.js (which also draws the goal bar). Leaving the chat
	// makes the goal WAIT rather than stop: it only advances while its chat is open, because the
	// automatic round is the browser sending a message into the chat on screen. Stop PAUSES it, and
	// the resume button on the bar carries on.
	// Since 2026-11-16 (owner) typing during a goal no longer pauses it. The message joins the goal:
	// the running round reads it at its next step (steer, goal mode) and every later round carries it
	// in its block (g.them).
	function goalStore() {
		if (typeof window !== 'undefined' && window.NaotaGoals) return window.NaotaGoals;
		try {
			return require('./chat-goal.js');
		} catch (e) {
			return null;
		}
	}

	// A goal set in a brand new chat, waiting for the session id of its first message.
	var goalAwaitingSession = null;

	function currentSid() {
		var bridge = chatApi();
		return bridge ? bridge.sid() || null : null;
	}

	function goalOf(sid) {
		var store = goalStore();
		return store && sid ? store.theoSid(sid) : null;
	}

	function currentGoal() {
		return goalOf(currentSid());
	}

	function isRunning(goal) {
		return Boolean(goal) && goal.state === 'running';
	}

	// Every path that ends a goal comes here. With no argument it ends the goal of the chat on
	// screen. When the ended goal belongs to the chat on screen, its Stop goal buttons grey out.
	function ketThucMucTieu(g) {
		var store = goalStore();
		var goal = g || currentGoal();
		var onScreen = !goal || goal.sid === currentSid();
		if (goal && store) store.xoa(goal.id);
		if (typeof document === 'undefined' || !onScreen) return;
		var stopButtons = document.querySelectorAll('.goal-round-stop');
		for (var i = 0; i < stopButtons.length; i++) stopButtons[i].disabled = true;
	}

	async function runGoal(arg) {
		var existing = currentGoal();
		if (laLenhTat(arg)) {
			if (!existing) return say(tw('lenh.goal_none'));
			ketThucMucTieu(existing);
			return say(tw('lenh.goal_stopped'));
		}
		if (!arg) {
			if (!existing) return say(tw('lenh.goal_need', { n: GOAL_TOI_DA }));
			var progress = { dk: shorten(existing.dk, 120), v: existing.vong, n: existing.toiDa };
			if (existing.state === 'paused') return say(tw('lenh.goal_status_paused', progress));
			return say(tw('lenh.goal_status', progress));
		}
		var block = await fetchBlock({ kind: 'goal', dk: arg, vong: 1, toi_da: GOAL_TOI_DA });
		if (!block) return say(tw('lenh.err_net'));
		// The store keeps one goal per chat, so a new goal replaces the old one.
		if (existing) ketThucMucTieu(existing);
		var goal = { sid: currentSid(), brain: currentBrain(), dk: arg, toiDa: GOAL_TOI_DA };
		// A new chat has no id yet: the goal is stored once app.js reports the first message's id.
		if (goal.sid) goalStore().them(goal);
		else goalAwaitingSession = goal;
		say(tw('lenh.goal_start', { dk: shorten(arg, 120), n: GOAL_TOI_DA }));
		chatApi().send(arg, { prefix: block, goal: true });
	}

	// app.js calls this as soon as the session id of the message just sent is known: a goal set in
	// a NEW chat (no id yet) takes that session's id.
	function daGui(sid, opts) {
		if (goalAwaitingSession && opts && opts.goal && sid) {
			goalAwaitingSession.sid = sid;
			goalStore().them(goalAwaitingSession);
		}
		goalAwaitingSession = null;
	}

	// Fold one owner message into a goal: kept for every later round (newest last), and one more
	// round allowed, within the hard ceiling.
	function absorbAddition(goal, text) {
		var addition = String(text || '')
			.replace(/\s+/g, ' ')
			.trim()
			.slice(0, 300);
		if (!addition) return;
		goal.them = (goal.them || []).concat([addition]).slice(-GOAL_ADDITIONS_KEPT);
		goal.toiDa = Math.min(GOAL_HARD_CEILING, Math.max(goal.toiDa, goal.vong + 1));
	}

	// The owner typed while a round is RUNNING (app.js sent it to that round as a goal steer). The
	// goal goes on: the round reads it next step and later rounds carry it. Until the round has read
	// it (boSungDaDoc) its "done" cannot end the goal. False when no goal runs in that chat.
	function gopBoSung(sid, text) {
		var goal = goalOf(sid);
		if (!isRunning(goal)) return false;
		absorbAddition(goal, text);
		goal.moi = true;
		goalStore().luu();
		return true;
	}

	// steer_read for chat `sid`: the running round took the owner's message in.
	function boSungDaDoc(sid) {
		var goal = goalOf(sid);
		if (goal) goal.moi = false;
	}

	// The owner typed while the goal runs but NO round is running (between rounds, or the goal is
	// waiting): the message goes as a normal turn, the goal absorbs it and its next round follows
	// that turn straight away (hetLuot), without pausing.
	function chenNgang(sid, text) {
		var goal = goalOf(sid);
		if (!isRunning(goal)) return;
		absorbAddition(goal, text);
		goal.tiepNgay = true;
		goal.xongLuot = false;
		goalStore().luu();
		say(tw('lenh.goal_merged'));
	}

	// The chat's Stop button (stopCurrent): the turn is cut short and the goal pauses, not lost.
	function tamDungVi(sid) {
		var bridge = chatApi();
		var goal = goalOf(sid === undefined ? currentSid() : sid);
		if (!isRunning(goal)) return;
		var store = goalStore();
		store.tamDung(goal);
		if (bridge && bridge.dangChay(goal.sid)) {
			goal.catNgang = true;
		} else {
			goal.tiepNgay = true;
			goal.xongLuot = false;
		}
		store.luu();
		say(tw('lenh.goal_paused'));
	}

	// "Stop goal" on a round's reminder line: ends the goal of the open chat for good.
	function dungMucTieu() {
		var goal = currentGoal();
		if (!goal) return;
		ketThucMucTieu(goal);
		say(tw('lenh.goal_stopped'));
	}

	// A round's answer arrived: remember its marker and whether it asked a question back. The
	// DECISION waits for hetLuot, because the turn is not closed yet (turn_done has not come).
	function ghiNhan(sid, marker, hoiLai) {
		var goal = goalOf(sid);
		if (goal && sid) goal.ket = { marker: marker, hoiLai: !!hoiLai };
	}

	function baoLoi(sid) {
		var goal = goalOf(sid);
		if (goal && sid) goal.ket = { loi: true };
	}

	// True while the goal's chat is on screen with no turn running in it.
	function chatIsFree(bridge, goal) {
		return bridge.sid() === goal.sid && !bridge.dangChay(goal.sid);
	}

	async function nextRound(goal) {
		var store = goalStore();
		var bridge = chatApi();
		var stillOurs = function () {
			return store.theoId(goal.id) === goal && goal.state === 'running';
		};
		if (!store || !stillOurs() || !bridge) return;
		// Chat left, or another turn started meanwhile: try again later.
		if (!chatIsFree(bridge, goal)) {
			goal.tiepNgay = true;
			return;
		}
		// The ceiling holds even when a round starts directly (after a pause or a page reload)
		// without passing through quyetDinhVongTiep.
		if (goal.vong >= goal.toiDa) {
			ketThucMucTieu(goal);
			return say(tw('lenh.goal_max', { n: goal.toiDa }));
		}
		goal.vong += 1;
		var block = await fetchBlock({
			kind: 'goal',
			dk: goal.dk,
			vong: goal.vong,
			toi_da: goal.toiDa,
			left: goal.left || '',
			them: JSON.stringify(goal.them || []),
		});
		// Deleted or stopped while the block was loading.
		if (!stillOurs()) {
			goal.vong -= 1;
			goal.tiepNgay = true;
			return;
		}
		if (!block) {
			ketThucMucTieu(goal);
			return say(tw('lenh.err_net'));
		}
		// Chat left, or the owner sent a message while the block loaded: go after that turn.
		if (!chatIsFree(bridge, goal)) {
			goal.vong -= 1;
			goal.tiepNgay = true;
			return;
		}
		goal.moi = false; // this round's block carries every owner addition
		store.luu();
		// No local note: app.js draws the round message itself as the collapsible round line.
		bridge.send(tw('lenh.goal_cont'), { prefix: block, goal: true });
	}

	function scheduleRound(goal) {
		setTimeout(function () {
			nextRound(goal);
		}, 300);
	}

	function stopMessage(verdict, goal) {
		switch (verdict.ly) {
			case 'dat':
				return tw('lenh.goal_done', { v: goal.vong });
			case 'khong_lam_duoc':
				return tw('lenh.goal_blocked', { why: verdict.why || '' });
			case 'het_vong':
				return tw('lenh.goal_max', { n: goal.toiDa });
			case 'khong_tien_trien':
				return tw('lenh.goal_stuck', { left: verdict.left || '' });
			case 'hoi_lai':
				return tw('lenh.goal_ask');
			case 'loi':
				return tw('lenh.goal_err');
			default:
				return tw('lenh.goal_unknown', { v: goal.vong });
		}
	}

	// Decide after a closed round and write the stop sentence into the goal's OWN chat (only called
	// while that chat is open).
	function settleRound(goal) {
		var verdict = quyetDinhVongTiep(goal, goal.ket);
		goal.ket = null;
		goal.xongLuot = false;
		if (verdict.act === 'tiep') {
			goal.left = verdict.left;
			if (goal.state === 'running') scheduleRound(goal);
			else goal.tiepNgay = true;
			goalStore().luu();
			return;
		}
		ketThucMucTieu(goal);
		say(stopMessage(verdict, goal));
	}

	// Try to move goal `goal` on: only when it runs, its chat is open and no turn is running.
	function tryAdvance(goal) {
		var bridge = chatApi();
		if (!isRunning(goal) || !bridge || !chatIsFree(bridge, goal)) return;
		if (goal.tiepNgay) {
			goal.tiepNgay = false;
			goal.xongLuot = false;
			goal.ket = null;
			scheduleRound(goal);
		} else if (goal.xongLuot) {
			settleRound(goal);
		}
	}

	// turn_done of session `sid` (any chat, background ones included): a round just closed.
	function hetLuot(sid) {
		var goal = goalOf(sid);
		var bridge = chatApi();
		if (!goal || !sid || !bridge) return;
		if (goal.catNgang) {
			// The turn was cut: its half result must not drive a decision.
			goal.catNgang = false;
			goal.ket = null;
			goal.tiepNgay = true;
			goal.xongLuot = false;
			goalStore().luu();
			return;
		}
		// Waiting to start the next round (the turn that ended was the owner's message): go now.
		if (goal.tiepNgay) {
			goal.ket = null;
			tryAdvance(goal);
			return;
		}
		goal.xongLuot = true;
		// A new turn is already running (a message typed in between).
		if (bridge.dangChay(sid)) return;
		// Paused with its chat open: decide right away so "done" or "blocked" is reported at once.
		if (goal.state === 'paused' && bridge.sid() === sid) return settleRound(goal);
		tryAdvance(goal);
	}

	// Buttons on the goal bar (chat-goal.js).
	function goalAct(act, id) {
		var store = goalStore();
		var goal = store && store.theoId(id);
		if (!goal) return;
		var sessions = typeof window !== 'undefined' && window.NaotaSessions;
		var elsewhere = goal.sid !== currentSid();
		switch (act) {
			case 'del':
				ketThucMucTieu(goal);
				if (!elsewhere) say(tw('lenh.goal_deleted'));
				return;
			case 'pause':
				store.tamDung(goal);
				store.luu();
				return;
			case 'resume':
				store.chayLai(goal);
				store.luu();
				// Open its chat; the sessions-changed event then moves it on.
				if (elsewhere && sessions) sessions.open(goal.sid);
				else tryAdvance(goal);
				return;
			case 'open':
				if (elsewhere && sessions) sessions.open(goal.sid);
				return;
		}
	}

	var COMMANDS = {
		help: runHelp,
		status: runStatus,
		model: runModel,
		brain: runBrain,
		retry: runRetry,
		usage: runUsage,
		tasks: runTasks,
		compact: runCompact,
		plan: runPlan,
		memory: runMemory,
		export: runExport,
		goal: runGoal,
	};

	async function chay(cmd, arg) {
		var text = String(arg || '').trim();
		if (!Object.prototype.hasOwnProperty.call(COMMANDS, cmd)) return;
		try {
			return await COMMANDS[cmd](text);
		} catch (e) {
			say(tw('lenh.err_net'));
		}
	}

	var api = {
		GOAL_TOI_DA,
		tachMucTieu,
		quyetDinhVongTiep,
		gonSo,
		dinhDangTrangThai,
		dinhDangMucDung,
		dinhDangViec,
		dinhDangBoNho,
		dinhDangXuat,
		tenFileXuat,
		vaLinkBoNho,
		khopTen,
		laLenhTat,
		boKhoiDieuKhien,
		chay,
		daGui,
		chenNgang,
		gopBoSung,
		boSungDaDoc,
		dungMucTieu,
		ghiNhan,
		baoLoi,
		hetLuot,
		tamDungVi,
		goalAct,
		// Whether the goal of the open chat (or of `sid`) is RUNNING: app.js uses it to know that
		// typing now cuts into an automatic round.
		dangCoMucTieu: function (sid) {
			return isRunning(goalOf(sid === undefined ? currentSid() : sid));
		},
		docVong,
		vongHtml,
		xuatHoiThoai,
		ketThucMucTieu,
	};

	if (typeof window !== 'undefined') {
		window.NaotaLenh = api;
		// Reopening a chat whose goal is waiting lets it carry on.
		window.addEventListener('naota:sessions-changed', function () {
			var store = goalStore();
			var sid = currentSid();
			if (store && sid) tryAdvance(store.theoSid(sid));
		});
	}
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
