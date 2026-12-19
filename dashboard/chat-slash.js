// Slash commands of the web chat box. The pure half (parsing, routing, menu rows, search) runs
// under node for the tests; the pop-up menu and the input highlight at the bottom need a browser.
(function () {
	var SESSION_COMMANDS = ['new', 'reset', 'stop'];

	// System commands run in place in the chat box (chat-lenh.js handles them). `needArg` marks the
	// ones that wrap some text (/plan, /goal): picking them from the menu only types "/plan " so the
	// user keeps writing. The i18n keys live here as data, not built at run time, so the tests can
	// check that every key exists.
	var SYSTEM_COMMANDS = [
		{ cmd: 'help', label: 'lenh.help_name', hint: 'lenh.help_desc' },
		{ cmd: 'status', label: 'lenh.status_name', hint: 'lenh.status_desc' },
		{ cmd: 'model', label: 'lenh.model_name', hint: 'lenh.model_desc' },
		{ cmd: 'brain', label: 'lenh.brain_name', hint: 'lenh.brain_desc' },
		{ cmd: 'retry', label: 'lenh.retry_name', hint: 'lenh.retry_desc' },
		{ cmd: 'usage', label: 'lenh.usage_name', hint: 'lenh.usage_desc' },
		{ cmd: 'tasks', label: 'lenh.tasks_name', hint: 'lenh.tasks_desc' },
		{ cmd: 'compact', label: 'lenh.compact_name', hint: 'lenh.compact_desc' },
		{ cmd: 'plan', label: 'lenh.plan_name', hint: 'lenh.plan_desc', needArg: true },
		{ cmd: 'memory', label: 'lenh.memory_name', hint: 'lenh.memory_desc' },
		{ cmd: 'export', label: 'lenh.export_name', hint: 'lenh.export_desc' },
		{ cmd: 'goal', label: 'lenh.goal_name', hint: 'lenh.goal_desc', needArg: true },
	];
	var SYSTEM_NAMES = [];
	var ARG_COMMANDS = [];
	SYSTEM_COMMANDS.forEach(function (entry) {
		SYSTEM_NAMES.push(entry.cmd);
		if (entry.needArg) ARG_COMMANDS.push(entry.cmd);
	});

	function lower(value) {
		return String(value || '').toLowerCase();
	}

	// A command that wraps text works anywhere in the message, the rest of the text being its
	// content (the owner typed "...do it for me /goal" at the end and got a plain chat). Commands
	// without content still count only at the start, or the sentence being written would be lost.
	function takesArgument(cmd) {
		return ARG_COMMANDS.indexOf(lower(cmd)) !== -1;
	}
	// Mid-sentence a skill of the same name (a skill called "plan") still wins, as before.
	function argCommandInline(cmd) {
		return takesArgument(cmd) && !hasSkill(cmd);
	}

	// Text from the dictionary: window.t in a browser (i18n/index.js loads first), vi.json under
	// node. Named tw, not t, so it never collides with a local t.
	function tw(key) {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			return require('./i18n/vi.json')[key] || key;
		} catch (e) {
			return key;
		}
	}

	// Skills and partners (agents, workflows) the menu loaded. They matter for tokens in the middle of
	// a sentence: matching by shape alone would turn '/home/user/x' or '3/4' into commands.
	var skillSlugs = [];
	var partnerRows = [];

	function setKnownPartners(agents, workflows) {
		partnerRows = buildMenu([], agents, workflows).filter(function (row) {
			return row.kind === 'agent' || row.kind === 'workflow';
		});
	}

	function setKnownSkills(list) {
		skillSlugs = (list || [])
			.map(function (entry) {
				return typeof entry === 'string' ? entry : entry && entry.slug;
			})
			.filter(Boolean)
			.map(lower);
	}

	function hasSkill(cmd) {
		return skillSlugs.indexOf(lower(cmd)) !== -1;
	}

	// The partner a token names: its menu name ("agent-viet-bai"), or the bare slug ("viet-bai") when
	// no skill has that name and exactly one partner does. People type an agent's name without the
	// menu's "agent-" prefix, and the bare name used to fall through to a plain chat.
	function findPartner(cmd) {
		var token = lower(cmd);
		var exact = partnerRows.find(function (row) {
			return row.cmd === token;
		});
		if (exact) return exact;
		if (hasSkill(token)) return null;
		var bySlug = partnerRows.filter(function (row) {
			return lower(row.slug) === token;
		});
		return bySlug.length === 1 ? bySlug[0] : null;
	}

	// "/token rest of text" at the very start of the message.
	function parseSlash(text) {
		if (typeof text !== 'string') return null;
		var found = /^\/([a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$/.exec(text);
		return found ? { cmd: found[1].toLowerCase(), arg: (found[2] || '').trim() } : null;
	}

	// A command in the middle of a sentence ("write it with /viet-email"). To avoid false hits the
	// slash must open the text or follow whitespace (not 'https://', not '3/4'), the token must be a
	// real skill or partner (not '/home/user/x'), and session commands never count there: running
	// "please /reset" for real would wipe the conversation. Punctuation stuck to the token
	// ("/goal." "(/plan)") still counts, since people write Vietnamese with punctuation; a further
	// slash ('/home/user') does not.
	var TRAILING_PUNCT = '[.,!?;:\u2026)\\]"\'\u201d]*';
	var INLINE_TOKEN = new RegExp(
		'(^|\\s)\\/([a-zA-Z0-9_-]+)(?=' + TRAILING_PUNCT + '(?:\\s|$))',
		'g',
	);
	var LEADING_PUNCT = new RegExp('^' + TRAILING_PUNCT);

	// A mid-sentence token is a command when it names a real skill or partner, or a command that
	// wraps text.
	function acceptedInline(cmd) {
		return hasSkill(cmd) || !!findPartner(cmd) || argCommandInline(cmd);
	}

	function eachInlineToken(text, visit) {
		var found;
		INLINE_TOKEN.lastIndex = 0;
		while ((found = INLINE_TOKEN.exec(text)) !== null) {
			if (visit(found) === false) return false;
		}
		return true;
	}

	// The match that decides: a /goal or /plan anywhere wins (it wraps the whole job, skills named
	// in it included), otherwise the LAST skill or partner, the most recent thing typed. `skip`
	// leaves out one match (the token at the start, already looked at).
	function pickInlineMatch(text, skip) {
		var lastAccepted = null;
		var wrapper = null;
		eachInlineToken(text, function (found) {
			if (skip && skip(found)) return;
			if (argCommandInline(found[2])) wrapper = found;
			else if (acceptedInline(found[2])) lastAccepted = found;
		});
		return wrapper || lastAccepted;
	}

	function startsAtZero(found) {
		return found.index === 0;
	}

	// The start token decides unless it is a skill nobody knows; then a /goal or /plan later in the
	// text is the real intent.
	function headDecides(cmd) {
		return classify(cmd) !== 'skill' || hasSkill(cmd) || !!findPartner(cmd);
	}

	function squeeze(value) {
		return value.trim().replace(/\s{2,}/g, ' ');
	}

	function parseSlashAnywhere(text) {
		if (typeof text !== 'string') return null;
		var head = parseSlash(text);
		if (head && headDecides(head.cmd)) return head;
		var hit = pickInlineMatch(text, head ? startsAtZero : null);
		if (!hit) return head;
		if (head && !argCommandInline(hit[2])) return head;
		var tokenStart = hit.index + hit[1].length;
		var tokenEnd = tokenStart + 1 + hit[2].length;
		var before = text.slice(0, tokenStart);
		var after = text.slice(tokenEnd);
		var stuck = (after.match(LEADING_PUNCT) || [''])[0];
		// Two versions of the remaining text, for two uses:
		//   arg       drops the token and the punctuation stuck to it (partners and /goal /plan:
		//             "/agent-x" is an address, "/goal" a switch, neither belongs in the content);
		//   argGiuTen keeps the name and drops only the slash (skills: the name is often part of
		//             the sentence, "Skill /viet-bai-x will be the main one", and cutting it out
		//             left a sentence with a word missing).
		return {
			cmd: hit[2].toLowerCase(),
			arg: squeeze(before + ' ' + after.slice(stuck.length)),
			argGiuTen: squeeze(before + hit[2] + after),
			giuaCau: true,
		};
	}

	// True when the message carries a command-shaped token that the loaded lists do not know. The
	// page loads them on open and when "/" is typed (5 s cache), so a skill, agent or workflow added
	// during the conversation looks like plain text; app.js reloads once on this flag, then routes.
	function coLenhLa(text) {
		if (typeof text !== 'string' || text.indexOf('/') === -1) return false;
		var unknown = false;
		eachInlineToken(text, function (found) {
			var token = found[2].toLowerCase();
			var builtIn = SESSION_COMMANDS.indexOf(token) !== -1 || SYSTEM_NAMES.indexOf(token) !== -1;
			if (builtIn || acceptedInline(token)) return true;
			unknown = true;
			return false;
		});
		return unknown;
	}

	// The span {start, end} to highlight in the input: exactly the token route() will use, or null.
	// At the start only a real command is marked (half-typed "/go" is not one yet); in the middle,
	// as in parseSlashAnywhere, a real skill or partner, the last one.
	function vungLenh(text) {
		if (typeof text !== 'string' || text.indexOf('/') === -1) return null;
		var lead = /^\/([a-zA-Z0-9_-]+)(?=\s|$)/.exec(text);
		var hit = pickInlineMatch(text, lead ? startsAtZero : null);
		// A /goal or /plan later in the text beats the start token, as in route().
		var wrapperLater = hit && argCommandInline(hit[2]);
		if (lead && !wrapperLater && headDecides(lead[1].toLowerCase())) {
			return { start: 0, end: lead[1].length + 1 };
		}
		if (!hit) return null;
		var from = hit.index + hit[1].length;
		return { start: from, end: from + hit[2].length + 1 };
	}

	// Width in characters (monospace) of the menu's command column: the longest command shown,
	// between 7 and 18. Every row shares it, so the descriptions start in one straight column.
	function cotLenh(items) {
		var widest = (items || []).reduce(function (most, row) {
			return Math.max(most, String((row && row.cmd) || '').length + 1);
		}, 0);
		return Math.min(Math.max(widest, 7), 18);
	}

	// Menu section of a row: commands (session and system together), agents, workflows, skills.
	function nhomCua(row) {
		var kind = row.kind;
		return kind === 'session' || kind === 'system' ? 'cmd' : kind;
	}

	function classify(cmd) {
		if (SESSION_COMMANDS.indexOf(cmd) !== -1) return 'session';
		if (SYSTEM_NAMES.indexOf(cmd) !== -1) return 'system';
		return 'skill';
	}

	// A skill command becomes a context block PUT BEFORE the user's words, never a rewrite of them.
	// The old template wrapped their sentence inside one of ours and the server stored that as the
	// user's message, so a reopened chat showed words they never typed. A bracket block ending in
	// "]\n\n" is the shape app.js (chuNguoiGo) already strips before drawing the bubble, like the
	// open-file and attachment blocks, so the bubble, Resend and Edit all see what was typed.
	// `giuaCau`: naming a skill mid-sentence is talking ABOUT it, not ordering it, so the note is
	// softer; typing it at the start is a clear order.
	function buildSkillInvocation(cmd, arg, giuaCau) {
		var request = String(arg || '').trim() || '/' + cmd;
		var note = giuaCau
			? 'Người dùng có nhắc tên skill này trong câu. Dùng nó nếu phù hợp, còn lại cứ làm đúng ' +
				'yêu cầu bên dưới.'
			: 'Hãy dùng skill này để làm việc dưới đây.';
		if (!hasSkill(cmd)) {
			note += ' Brain không có skill tên này thì cứ xử lý yêu cầu bên dưới như bình thường.';
		}
		return '[SKILL: ' + cmd + '\n' + note + ']\n\n' + request;
	}

	function route(text) {
		var parsed = parseSlashAnywhere(text);
		if (!parsed) return { type: 'passthrough' };
		var cmd = parsed.cmd;
		var kind = classify(cmd);
		if (kind === 'session') return { type: 'session', cmd: cmd };
		// System commands run from the start of the message, or from anywhere when they wrap text.
		// Any other system name mid-sentence goes on to the partner and skill branches below.
		if (kind === 'system' && (!parsed.giuaCau || argCommandInline(cmd))) {
			return { type: 'system', cmd: cmd, arg: parsed.arg };
		}
		var partner = findPartner(cmd);
		if (partner) return { type: partner.kind, slug: partner.slug, message: parsed.arg };
		var body = parsed.argGiuTen || parsed.arg;
		return { type: 'skill', cmd: cmd, message: buildSkillInvocation(cmd, body, !!parsed.giuaCau) };
	}

	// Built on every call rather than once: the labels come from the dictionary, and the user can
	// switch language without reloading the page.
	function sessionItems() {
		function item(cmd, name, desc) {
			return { kind: 'session', cmd: cmd, name: name, desc: desc };
		}
		return [
			item('new', tw('top.new_chat'), tw('slash.new_desc')),
			item('reset', tw('slash.reset_name'), tw('slash.reset_desc')),
			item('stop', tw('slash.stop_name'), tw('slash.stop_desc')),
		];
	}

	function systemItems() {
		return SYSTEM_COMMANDS.map(function (entry) {
			return {
				kind: 'system',
				cmd: entry.cmd,
				needArg: !!entry.needArg,
				name: tw(entry.label),
				desc: tw(entry.hint),
			};
		});
	}

	function partnerItem(kind, source) {
		return {
			kind: kind,
			slug: source.slug,
			cmd: kind + '-' + source.slug,
			name: source.name || source.slug,
			group: source.group || '',
			desc: source.role || source.description || '',
		};
	}

	function buildMenu(skills, agents, workflows) {
		var rows = sessionItems().concat(systemItems());
		(agents || []).forEach(function (agent) {
			if (agent.slug) rows.push(partnerItem('agent', agent));
		});
		(workflows || []).forEach(function (flow) {
			if (flow.slug && flow.status === 'active') rows.push(partnerItem('workflow', flow));
		});
		(skills || []).forEach(function (skill) {
			// A skill named like a session or system command could never run from the start of a
			// message (the command wins), so it gets no row that would lead nowhere.
			if (!skill || !skill.slug || classify(lower(skill.slug)) !== 'skill') return;
			rows.push({
				kind: 'skill',
				cmd: skill.slug,
				name: skill.name || skill.slug,
				group: skill.group || '',
				desc: skill.description || '',
			});
		});
		return rows;
	}

	function normalizeSearch(value) {
		return String(value || '')
			.normalize('NFD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/[đĐ]/g, 'd')
			.toLowerCase()
			.replace(/[-_]+/g, ' ')
			.replace(/\s+/g, ' ')
			.trim();
	}

	// 0 exact name or command, 1 starts with the query, 2 contains it, 3 matched only by words.
	function matchRank(name, cmd, query) {
		if (name === query || cmd === query) return 0;
		if (name.indexOf(query) === 0 || cmd.indexOf(query) === 0) return 1;
		if (name.indexOf(query) !== -1 || cmd.indexOf(query) !== -1) return 2;
		return 3;
	}

	function filterItems(items, query) {
		var list = items || [];
		var wanted = normalizeSearch(query);
		if (!wanted) return list.slice();
		var words = wanted.split(' ').filter(Boolean);
		var ranked = [];
		list.forEach(function (row, position) {
			var name = normalizeSearch(row.name);
			var cmd = normalizeSearch(row.cmd);
			var haystack = [name, cmd, normalizeSearch([row.desc, row.group, row.kind].join(' '))].join(
				' ',
			);
			var all = words.every(function (word) {
				return haystack.indexOf(word) !== -1;
			});
			if (all) ranked.push({ row: row, rank: matchRank(name, cmd, wanted), position: position });
		});
		ranked.sort(function (a, b) {
			return a.rank - b.rank || a.position - b.position;
		});
		return ranked.map(function (entry) {
			return entry.row;
		});
	}

	// The command token being typed right before the caret: {start, query, atHead} or null.
	// atHead means it starts the input, the only place session commands are offered.
	function tokenAtCaret(text, caret) {
		if (typeof text !== 'string') return null;
		var upTo = typeof caret === 'number' ? caret : text.length;
		var found = /(^|\s)\/([\p{L}\p{M}0-9_-]*)$/u.exec(text.slice(0, upTo));
		if (!found) return null;
		var start = found.index + found[1].length;
		return { start: start, query: found[2], atHead: start === 0 };
	}

	var api = {
		parseSlash,
		parseSlashAnywhere,
		coLenhLa,
		tokenAtCaret,
		setKnownSkills,
		setKnownPartners,
		SESSION_COMMANDS,
		SYSTEM_COMMANDS: SYSTEM_NAMES,
		classify,
		buildSkillInvocation,
		route,
		vungLenh,
		cotLenh,
		nhomCua,
		buildMenu,
		filterItems,
		normalizeSearch,
	};

	if (typeof window !== 'undefined') window.NaotaSlash = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;

	if (typeof window === 'undefined' || typeof document === 'undefined') return;

	// ===== The pop-up menu (browser only) =====

	var menu = null;
	var shown = [];
	var selected = 0;
	var typing = null; // tokenAtCaret of the latest input event
	var inputRun = 0; // bumps on every input and hide, so a slow load cannot reopen a closed menu
	var lists = { skills: null, agents: [], workflows: [], brain: null, at: 0 };

	function chatInput() {
		return document.getElementById('chatInput');
	}

	function menuBox() {
		if (!menu) {
			menu = document.createElement('div');
			menu.id = 'slashMenu';
			menu.className = 'slash-menu';
			menu.style.display = 'none';
			document.body.appendChild(menu);
		}
		return menu;
	}

	async function fetchList(kind, brain) {
		// prompt=0: the menu needs names and roles only, not each agent's system prompt.
		var query = (kind === 'agents' ? '?prompt=0&brain=' : '?brain=') + encodeURIComponent(brain);
		try {
			var response = await fetch('/' + kind + query);
			return response.ok ? await response.json() : {};
		} catch (e) {
			return {};
		}
	}

	async function loadSkills() {
		var brain = typeof window.currentBrainPath === 'function' ? window.currentBrainPath() : 'brain';
		var fresh = Date.now() - lists.at < 5000;
		if (lists.skills && lists.brain === brain && fresh) return lists.skills;
		try {
			var replies = await Promise.all(
				['skills', 'agents', 'workflows'].map(function (kind) {
					return fetchList(kind, brain);
				}),
			);
			lists.agents = replies[1].agents || [];
			lists.workflows = replies[2].workflows || [];
			api.setKnownPartners(lists.agents, lists.workflows);
			lists.at = Date.now();
			lists.skills = (replies[0] && replies[0].skills) || [];
		} catch (e) {
			lists.skills = [];
		}
		lists.brain = brain;
		// route() needs the real slugs to accept commands in the middle of a sentence.
		api.setKnownSkills(lists.skills);
		try {
			if (api.syncHighlight) api.syncHighlight(); // a skill just learned can be marked now
		} catch (e) {}
		return lists.skills;
	}

	// Reload the lists now, skipping the 5 s cache (app.js calls it before sending an unknown command).
	api.lamMoi = function () {
		lists.at = 0;
		return loadSkills();
	};
	// Mark the cache stale: the turn that just ended may have added a skill, agent or workflow.
	api.boCache = function () {
		lists.at = 0;
	};

	function hide() {
		inputRun++;
		if (menu) menu.style.display = 'none';
		shown = [];
		selected = 0;
	}

	function placeMenu(input) {
		// The input sits in a card with attachments above it; anchor to the card so none are covered.
		var anchor = input.closest('.hud-voice') || input;
		var box = anchor.getBoundingClientRect();
		menu.style.left = box.left + 'px';
		menu.style.width = box.width + 'px';
		menu.style.bottom = window.innerHeight - box.top + 6 + 'px';
	}

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"]/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}

	function sectionTitle(section) {
		var keys = { agent: 'ws.tab_agent', workflow: 'ws.tab_workflow', skill: 'slash.grp_skill' };
		return tw(keys[section] || 'slash.grp_cmd');
	}

	function menuRows() {
		return menu.querySelectorAll('.slash-item');
	}

	// One line per command. Before any filter text the rows come in titled sections; while filtering
	// they are ordered by match, so the section name moves to the end of each row instead.
	function rowHtml(row, section, titled) {
		var desc = row.desc ? '<span class="slash-desc">' + esc(row.desc) + '</span>' : '';
		var tag =
			!titled && section !== 'cmd'
				? '<span class="slash-kind">' + esc(sectionTitle(section)) + '</span>'
				: '';
		return (
			'<span class="slash-cmd">/' +
			esc(row.cmd) +
			'</span><span class="slash-text"><span class="slash-name">' +
			esc(row.name) +
			'</span>' +
			desc +
			'</span>' +
			tag
		);
	}

	function renderList() {
		menu.innerHTML = '';
		menu.style.setProperty('--slash-cmdw', api.cotLenh(shown) + 'ch');
		var titled = !(typing && typing.query);
		var lastSection = null;
		shown.forEach(function (row, index) {
			var section = api.nhomCua(row);
			if (titled && section !== lastSection) {
				var title = document.createElement('div');
				title.className = 'slash-head';
				title.textContent = sectionTitle(section);
				menu.appendChild(title);
			}
			lastSection = section;
			var line = document.createElement('div');
			line.className = index === selected ? 'slash-item active' : 'slash-item';
			line.setAttribute('role', 'option');
			line.innerHTML = rowHtml(row, section, titled);
			line.addEventListener('mousedown', function (event) {
				event.preventDefault();
				choose(index);
			});
			menu.appendChild(line);
		});
	}

	// Session commands and system commands that take no text run at once when picked.
	function runsAtOnce(row) {
		return row.kind === 'session' || (row.kind === 'system' && !row.needArg);
	}

	function choose(index) {
		var row = shown[index];
		if (!row) return;
		var input = chatInput();
		var token = typing;
		hide();
		if (runsAtOnce(row)) {
			input.value = '';
			if (typeof window.NaotaSend === 'function') window.NaotaSend('/' + row.cmd);
			return;
		}
		// Replace exactly the token being typed and keep the text around it: picking a command
		// mid-sentence must not erase the sentence. With no known token, replace the whole input.
		var text = input.value;
		var inserted = '/' + row.cmd + ' ';
		var from = token ? token.start : 0;
		input.value = token
			? text.slice(0, from) + inserted + text.slice(from + 1 + token.query.length)
			: inserted;
		var caret = from + inserted.length;
		input.focus();
		try {
			input.setSelectionRange(caret, caret);
		} catch (e) {}
		input.dispatchEvent(new Event('input'));
	}

	async function onInput() {
		var input = chatInput();
		// The menu opens while a command token is being typed right before the caret, anywhere.
		typing = api.tokenAtCaret(input.value, input.selectionStart);
		if (!typing) {
			hide();
			return;
		}
		menuBox();
		var run = ++inputRun;
		var skills = await loadSkills();
		if (run !== inputRun || !api.tokenAtCaret(input.value, input.selectionStart)) return;
		var rows = buildMenu(skills, lists.agents, lists.workflows);
		// Away from the start, offer only what does not run at once: /reset mid-sentence would wipe
		// the context being written. /goal and /plan stay, picking them only inserts the name.
		if (!typing.atHead) {
			rows = rows.filter(function (row) {
				return !runsAtOnce(row);
			});
		}
		shown = filterItems(rows, typing.query);
		selected = 0;
		if (!shown.length) {
			hide();
			return;
		}
		placeMenu(input);
		renderList();
		menu.style.display = 'block';
	}

	function moveSelection(step) {
		selected = (selected + step + shown.length) % shown.length;
		renderList();
		menuRows()[selected].scrollIntoView({ block: 'nearest' });
	}

	function onKeydown(event) {
		if (!menu || menu.style.display === 'none') return;
		var key = event.key;
		if (key === 'ArrowDown' || key === 'ArrowUp') {
			event.preventDefault();
			moveSelection(key === 'ArrowDown' ? 1 : -1);
		} else if (key === 'Enter' || key === 'Tab') {
			event.preventDefault();
			event.stopImmediatePropagation();
			choose(selected);
		} else if (key === 'Escape') {
			event.preventDefault();
			hide();
		}
	}

	// ===== Marking the typed command inside the input =====
	// A textarea cannot colour single words, so a MIRROR sits right under it: same font, padding and
	// width, same text, with the command token wrapped in <mark>. While a command is present the
	// input's own text is transparent (the caret still shows) and the mirror's text is what you see.
	// app.js often sets the value directly (clearing it after sending) without an input event, so
	// while marking, every animation frame compares the value again and redraws on any change.
	var mirror = null;
	var mirrorKey = '';
	var mirrorFrame = 0;
	var MIRRORED_STYLES = [
		'fontFamily',
		'fontSize',
		'fontWeight',
		'fontStyle',
		'lineHeight',
		'letterSpacing',
		'wordSpacing',
		'textIndent',
		'textTransform',
		'paddingTop',
		'paddingRight',
		'paddingBottom',
		'paddingLeft',
		'tabSize',
	];

	function stopMirror(input) {
		input.classList.remove('has-cmd');
		if (mirror) mirror.hidden = true;
		mirrorKey = '';
		if (mirrorFrame) {
			cancelAnimationFrame(mirrorFrame);
			mirrorFrame = 0;
		}
	}

	function placeMirror(input) {
		if (!mirror) {
			mirror = document.createElement('div');
			mirror.className = 'ci-hl';
			mirror.setAttribute('aria-hidden', 'true');
		}
		if (mirror.nextSibling !== input) input.parentNode.insertBefore(mirror, input);
	}

	// The mirror's text must start exactly where the input's does. An absolute box is not always
	// placed from the edge offsetLeft/offsetTop count from (a grid area, for one), so measure both
	// boxes and shift the mirror by whatever is left.
	function alignMirror(input) {
		var inputBox = input.getBoundingClientRect();
		var mirrorBox = mirror.getBoundingClientRect();
		var shiftX = inputBox.left + input.clientLeft - mirrorBox.left;
		var shiftY = inputBox.top + input.clientTop - mirrorBox.top;
		if (Math.abs(shiftX) > 0.25) mirror.style.left = parseFloat(mirror.style.left) + shiftX + 'px';
		if (Math.abs(shiftY) > 0.25) mirror.style.top = parseFloat(mirror.style.top) + shiftY + 'px';
	}

	function drawMirror(input, value, span) {
		var computed = getComputedStyle(input);
		MIRRORED_STYLES.forEach(function (prop) {
			mirror.style[prop] = computed[prop];
		});
		mirror.style.top = input.offsetTop + 'px';
		mirror.style.left = input.offsetLeft + 'px';
		mirror.style.width = input.clientWidth + 'px';
		mirror.style.height = input.clientHeight + 'px';
		mirror.innerHTML =
			esc(value.slice(0, span.start)) +
			'<mark class="ci-cmd">' +
			esc(value.slice(span.start, span.end)) +
			'</mark>' +
			esc(value.slice(span.end)) +
			'\n';
		mirror.hidden = false;
		alignMirror(input);
		mirror.scrollTop = input.scrollTop;
		input.classList.add('has-cmd');
	}

	function syncHl() {
		var input = chatInput();
		if (!input) return;
		var value = input.value;
		var span = api.vungLenh(value);
		if (!span) {
			stopMirror(input);
			return;
		}
		placeMirror(input);
		var key = [value, input.scrollTop, input.clientWidth, input.clientHeight, input.offsetTop].join(
			'|',
		);
		if (key !== mirrorKey || mirror.hidden) {
			mirrorKey = key;
			drawMirror(input, value, span);
		}
		if (mirrorFrame) cancelAnimationFrame(mirrorFrame);
		mirrorFrame = requestAnimationFrame(function () {
			mirrorFrame = 0;
			syncHl();
		});
	}
	api.syncHighlight = syncHl;

	api._initMenu = function () {
		var input = chatInput();
		if (!input) return;
		input.addEventListener('input', onInput);
		input.addEventListener('input', syncHl);
		input.addEventListener('scroll', syncHl);
		// This keydown handler must be registered BEFORE app.js's on the same element (handlers run
		// in registration order): this script loads first, and while the menu is open it stops
		// app.js's Enter handler with stopImmediatePropagation.
		input.addEventListener('keydown', onKeydown);
		input.addEventListener('blur', function () {
			setTimeout(hide, 120);
		});
		// Load the lists up front: a mid-sentence command is accepted only for a real slug, and
		// typing '/viet-email' by hand without ever opening the menu must work the first time.
		loadSkills().catch(function () {});
	};
	// #chatInput already exists when this script runs, so set up at once (before app.js). If the
	// load order ever changes, wait for DOMContentLoaded.
	if (chatInput()) api._initMenu();
	else document.addEventListener('DOMContentLoaded', api._initMenu);
})();
